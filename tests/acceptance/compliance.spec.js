const { test, expect } = require("@playwright/test");
const { csrfToken, login, resetSession } = require("./helpers");

test.use({ actionTimeout: 10000 });

const API = "/api/v1/management/compliance/";
const WEB = "/manage/management/compliance/";
const unique = () => `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`;
function day(offset = 0) {
  const date = new Date();
  date.setDate(date.getDate() + offset);
  return new Intl.DateTimeFormat("en-CA", { timeZone: "America/Sao_Paulo" }).format(date);
}
async function session(page, user) {
  await resetSession(page);
  await login(page, user);
  await expect(page).toHaveURL(/\/manage\/tasks\/$/);
}
async function list(page, resource) {
  const items = [];
  let url = API + resource + "/";
  while (url) {
    const response = await page.request.get(url);
    expect(response.status(), await response.text()).toBe(200);
    const payload = await response.json();
    items.push(...payload.results);
    if (payload.next) expect(new URL(payload.next).origin).toBe(new URL(page.url()).origin);
    url = payload.next;
  }
  return items;
}
async function mutate(page, method, resource, data = {}, status = 200, multipart = false) {
  const response = await page.request[method](API + resource, {
    [multipart ? "multipart" : "data"]: data,
    headers: { "X-CSRFToken": await csrfToken(page) },
  });
  expect(response.status(), await response.text()).toBe(status);
  return status === 204 ? null : response.json();
}
async function seed(page) {
  const program = (await list(page, "programs")).find(item => item.code === "ACE-TIC");
  expect(program).toBeTruthy();
  const campaign = (await list(page, "campaigns")).find(item => item.name === "Quarterly critical control campaign");
  const assessment = (await list(page, "assessments")).find(item => item.campaign === campaign.id);
  expect(assessment).toBeTruthy();
  return { program, assessment };
}
async function newCampaign(page) {
  const { program, assessment } = await seed(page);
  const campaign = await mutate(page, "post", "campaigns/", {
    program: program.id, name: `Aceite de conformidade ${unique()}`, starts_on: day(), due_date: day(20),
    controls: [assessment.program_control], reviewer: assessment.reviewer,
  }, 201);
  const created = (await list(page, "assessments")).find(item => item.campaign === campaign.id);
  expect(created).toBeTruthy();
  return { program, campaign, assessment: created };
}
async function newEngagement(page) {
  const { program, assessment } = await seed(page);
  const engagement = await mutate(page, "post", "external-audits/", {
    program: program.id, reference: `AUD-${unique()}`, title: "Auditoria de aceitação",
    audit_firm: "Auditoria de teste", scope: "Controles e evidências", starts_on: day(-2),
  }, 201);
  return { program, engagement, owner: assessment.executor };
}
async function submitForm(page, selector, fields, button) {
  const form = page.locator(selector);
  for (const [name, value] of Object.entries(fields)) {
    await form.locator(`[name="${name}"]`).fill(value);
  }
  await form.getByRole("button", { name: button, exact: true }).click();
}

test.beforeEach(async ({ page }) => {
  page.on("dialog", dialog => dialog.accept());
});

test("program drafts, baselines, and RASCI preserve validation and history", async ({ page }) => {
  await session(page, "bruno.governanca");
  const suffix = unique();
  await page.goto(WEB + "programs/create/");
  await page.locator('[name="code"]').fill(`PW-${suffix}`);
  await page.locator('[name="name"]').fill(`Programa ${suffix}`);
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1 })).toContainText(`Programa ${suffix}`);
  const programId = page.url().split("/").at(-2);
  const release = (await list(page, "catalogs"))[0];
  await page.goto(WEB + `programs/${programId}/revisions/create/`);
  await page.locator('[name="release"]').selectOption(release.id);
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Linha de base de controles r0.1.0-alpha.1");
  const baselineId = page.url().split("/").at(-2);
  await expect(page.getByRole("button", { name: "Ativar revisão" })).toBeDisabled();
  const control = (await list(page, "controls"))[0];
  const direct = await mutate(page, "post", "direct-controls/", { baseline: baselineId, control: control.id, rationale: "Requisito de aceitação" }, 201);
  await mutate(page, "post", `baselines/${baselineId}/activate/`, {}, 400);
  await page.reload();
  const defaults = page.locator('form[action$="/defaults/"]');
  await defaults.locator('[name="owner"]').selectOption({ label: "bruno.governanca" });
  await defaults.locator('[name="target_maturity"]').fill("3");
  await defaults.getByRole("button", { name: "Aplicar a todos" }).click();
  await expect(page.locator("main")).toContainText("Bruno Governanca");
  const controls = await list(page, "program-controls");
  const item = controls.find(item => item.baseline === baselineId);
  expect(item.rasci.map(item => item.responsibility).sort()).toEqual(["A", "R"]);
  const responsible = item.rasci.find(item => item.responsibility === "R");
  await mutate(page, "delete", `responsibilities/${responsible.id}/`, {}, 400);
  await mutate(page, "delete", `programs/${programId}/`, {}, 409);
  await mutate(page, "delete", `direct-controls/${direct.id}/`, {}, 204);
  await page.reload();
  await expect(page.getByRole("button", { name: "Ativar revisão" })).toBeDisabled();
  await mutate(page, "post", `programs/${programId}/archive/`, { reason: "" }, 400);
  await mutate(page, "post", `programs/${programId}/archive/`, { reason: "Revisão de aceitação concluída" });
  await mutate(page, "post", `programs/${programId}/adopt/`, { release: release.id, semver: "1.0.0" }, 400);
});

test("assessments require tests and valid evidence, freeze submission, and export CSV/PDF", async ({ page }) => {
  test.setTimeout(120000);
  await session(page, "bruno.governanca");
  const { program, campaign, assessment } = await newCampaign(page);
  await session(page, "diego.arquiteto");
  const url = WEB + `assessments/${assessment.id}/`;
  await page.goto(url);
  await page.getByRole("button", { name: "Submeter avaliação", exact: true }).click();
  await expect(page.locator(".ui-alert-danger")).toContainText("resultado geral");
  await page.getByRole("link", { name: "Executar avaliação", exact: true }).click();
  await page.locator('#id_result').selectOption("CONFORME");
  await page.locator('#id_actual_maturity').fill("3");
  await page.locator('#id_justification').fill("Amostra verificada no navegador.");
  for (const field of await page.locator('select[name$="-result"]').all()) await field.selectOption("PASS");
  await page.getByRole("button", { name: "Salvar rascunho", exact: true }).click();
  await page.getByRole("button", { name: "Salvar e submeter", exact: true }).click();
  await expect(page.locator(".ui-alert-warning")).toContainText("evidência");
  const content = Buffer.from("Evidência de aceitação: amostra conforme.\n");
  await mutate(page, "post", "evidence/", { assessment: assessment.id, title: "Arquivo inválido", file: { name: "falso.pdf", mimeType: "application/pdf", buffer: content } }, 400, true);
  const evidence = await mutate(page, "post", "evidence/", { assessment: assessment.id, title: "Amostra conforme", file: { name: "amostra.txt", mimeType: "text/plain", buffer: content } }, 201, true);
  expect(evidence.sha256).toBe(require("node:crypto").createHash("sha256").update(content).digest("hex"));
  const download = await page.request.get(API + `evidence/${evidence.id}/download/`);
  expect(download.status()).toBe(200);
  expect(await download.body()).toEqual(content);
  await page.reload();
  await page.getByRole("button", { name: "Salvar e submeter", exact: true }).click();
  await expect(page.locator(".content-heading")).toContainText("Apresentado");
  await mutate(page, "delete", `evidence/${evidence.id}/`, {}, 400);
  await mutate(page, "patch", `assessments/${assessment.id}/`, { actual_maturity: 0 }, 403);
  await session(page, "carla.conformidade");
  await mutate(page, "post", `assessments/${assessment.id}/return/`, { notes: "" }, 400);
  await page.goto(url);
  await submitForm(page, 'form[action$="/approve/"]', { notes: "Evidências e testes confirmados" }, "Aprovar");
  await expect(page.locator(".content-heading")).toContainText("Aprovada");
  const finished = await page.request.get(API + `campaigns/${campaign.id}/`);
  expect((await finished.json()).status).toBe("COMPLETED");
  for (const format of ["CSV", "PDF"]) {
    const report = await mutate(page, "post", "reports/", { program: program.id, campaign: campaign.id, format }, 201);
    await expect.poll(async () => {
      const response = await page.request.get(API + `reports/${report.id}/`);
      const current = await response.json();
      expect(current.status, current.error).not.toBe("FAILED");
      return current.status;
    }, { timeout: 45000 }).toBe("READY");
    const file = await page.request.get(API + `reports/${report.id}/download/`);
    expect(file.status()).toBe(200);
    if (format === "PDF") expect((await file.body()).subarray(0, 5).toString()).toBe("%PDF-");
    else expect(await file.text()).toContain(evidence.sha256);
  }
  await session(page, "hugo.auditor");
  await page.goto(url);
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  await expect(page.getByRole("button", { name: "Aprovar", exact: true })).toHaveCount(0);
  await mutate(page, "post", `assessments/${assessment.id}/approve/`, {}, 403);
});

test("cancellation freezes assessments and requires justification", async ({ page }) => {
  await session(page, "bruno.governanca");
  const { campaign, assessment } = await newCampaign(page);
  await mutate(page, "post", `campaigns/${campaign.id}/cancel/`, { reason: "" }, 400);
  await page.goto(WEB + `campaigns/${campaign.id}/`);
  await page.locator("summary").filter({ hasText: "Cancelar campanha" }).click();
  await submitForm(page, 'form[action$="/cancel/"]', { reason: "Campanha duplicada para revisão" }, "Confirmar cancelamento");
  await expect(page.locator(".content-heading")).toContainText("Cancelada");
  await session(page, "diego.arquiteto");
  await page.goto(WEB + `assessments/${assessment.id}/`);
  await expect(page.getByRole("link", { name: "Executar avaliação", exact: true })).toHaveCount(0);
  await mutate(page, "patch", `assessments/${assessment.id}/`, { actual_maturity: 0 }, 400);
  await mutate(page, "post", `assessments/${assessment.id}/submit/`, {}, 400);
  await mutate(page, "post", "evidence/", { assessment: assessment.id, title: "Tardia", url: "https://example.org/evidence" }, 400, true);
});

test("diligence supports correction, extension, review, delivery, and closure", async ({ page }) => {
  test.setTimeout(90000);
  await session(page, "carla.conformidade");
  const { engagement, owner } = await newEngagement(page);
  const reference = `DIL-${unique()}`;
  await page.goto(WEB + `external-audits/${engagement.id}/diligences/create/`);
  for (const [name, value] of Object.entries({ reference, title: "Amostras solicitadas", request_text: "Enviar registros dos controles", received_on: day(), response_due_date: day(-1) })) {
    await page.locator(`[name="${name}"]`).fill(value);
  }
  await page.locator('[name="owner"]').selectOption(String(owner));
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page.locator(".error-summary")).toContainText("recebimento");
  await page.locator('[name="response_due_date"]').fill(day(10));
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1 })).toContainText(reference);
  const url = page.url();
  const id = url.split("/").at(-2);
  await mutate(page, "post", `audit-diligences/${id}/close/`, { notes: "Antes do envio" }, 400);
  await session(page, "diego.arquiteto");
  await page.goto(url);
  await page.getByRole("link", { name: "Solicitar prorrogação", exact: true }).click();
  await page.locator('[name="requested_due_date"]').fill(day(5));
  await page.locator('[name="justification"]').fill("Amostra adicional");
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page.locator(".error-summary")).toContainText("posterior");
  await page.locator('[name="requested_due_date"]').fill(day(20));
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page).toHaveURL(url);
  const extension = (await list(page, "audit-diligence-extensions")).find(item => item.diligence === id);
  await mutate(page, "post", `audit-diligence-extensions/${extension.id}/approve/`, {}, 400);
  await submitForm(page, 'form[action$="/responses/submit/"]', { response_text: "Primeira versão da resposta" }, "Submeter à revisão da 2ª linha");
  await expect(page.locator(".content-heading")).toContainText("Em revisão");
  await session(page, "carla.conformidade");
  await page.goto(url);
  await page.locator(`form[action$="/diligence-extensions/${extension.id}/approve/"]`).getByRole("button", { name: "Aprovar", exact: true }).click();
  await submitForm(page, 'form[action*="/diligence-responses/"][action$="/return/"]', { notes: "Detalhar a amostra" }, "Devolver");
  await expect(page.locator(".content-heading")).toContainText("Em atendimento");
  await session(page, "diego.arquiteto");
  await page.goto(url);
  await submitForm(page, 'form[action$="/responses/submit/"]', { response_text: "Versão final: dez registros examinados" }, "Submeter à revisão da 2ª linha");
  await session(page, "carla.conformidade");
  await page.goto(url);
  await page.locator('form[action*="/diligence-responses/"][action$="/approve/"]').getByRole("button", { name: "Aprovar", exact: true }).click();
  await submitForm(page, 'form[action$="/send/"]', { delivery_reference: "PROTOCOLO-ACEITE" }, "Registrar envio externo");
  await expect(page.locator(".content-heading")).toContainText("Respondida");
  await submitForm(page, 'form[action$="/close/"]', { notes: "Recebimento confirmado pela auditoria" }, "Encerrar diligência");
  await expect(page.locator(".content-heading")).toContainText("Encerrada");
  await mutate(page, "post", "audit-diligence-documents/", { diligence: id, direction: "RESPONSE", title: "Documento tardio", url: "https://example.org/late" }, 400, true);
});

test("external findings preserve records and independent response review", async ({ page }) => {
  test.setTimeout(120000);
  await session(page, "carla.conformidade");
  const { engagement, owner } = await newEngagement(page);
  const suffix = unique();
  await page.goto(WEB + `external-audits/${engagement.id}/reports/create/`);
  for (const [name, value] of Object.entries({ reference: `REL-${suffix}`, title: "Relatório original de aceitação", issued_on: day(), received_on: day(), response_due_date: day(10) })) {
    await page.locator(`[name="${name}"]`).fill(value);
  }
  await page.locator('[name="file"]').setInputFiles({ name: "relatorio.txt", mimeType: "text/plain", buffer: Buffer.from("Relatório original: corrigir os controles.") });
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1 })).toContainText("Relatório original de aceitação");
  const reportId = page.url().split("/").at(-2);
  await page.goto(WEB + `audit-reports/${reportId}/findings/create/`);
  for (const [name, value] of Object.entries({ reference: `ACH-${suffix}`, title: `Achado ${suffix}`, description: "A revisão dos controles precisa de evidência", response_due_date: day(10), remediation_due_date: day(30) })) {
    await page.locator(`[name="${name}"]`).fill(value);
  }
  await page.locator('[name="severity"]').selectOption("HIGH");
  await page.locator('[name="owner"]').selectOption(String(owner));
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(`Achado ${suffix}`);
  const url = page.url();
  const findingId = url.split("/").at(-2);
  await session(page, "diego.arquiteto");
  await page.goto(url);
  await page.getByRole("link", { name: "Adicionar providência", exact: true }).click();
  for (const [name, value] of Object.entries({ title: "Revisar registros", description: "Conferir e documentar os controles", due_date: day(31) })) {
    await page.locator(`[name="${name}"]`).fill(value);
  }
  await page.locator('[name="owner"]').selectOption(String(owner));
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page.locator(".error-summary")).toContainText("prazo");
  await page.locator('[name="due_date"]').fill(day(20));
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page).toHaveURL(url);
  await session(page, "carla.conformidade");
  await page.goto(url);
  const riskForm = page.locator('form[action$="/risks/"]');
  const riskOption = await riskForm.locator('[name="risks"] option').first().getAttribute("value");
  await riskForm.locator('[name="risks"]').selectOption(riskOption);
  await riskForm.getByRole("button", { name: "Registrar triagem", exact: true }).click();
  await mutate(page, "post", `external-audits/${engagement.id}/close/`, {}, 400);
  await session(page, "diego.arquiteto");
  await page.goto(url);
  await submitForm(page, 'form[action$="/move/COMPLETED/"]', { completion_notes: "Registros revisados" }, "Concluir providência");
  await expect(page.locator(".ui-alert-danger")).toContainText("evidência");
  const evidenceForm = page.locator('form[action$="/move/COMPLETED/"]');
  await evidenceForm.locator('[name="title"]').fill("Registro da correção");
  await evidenceForm.locator('[name="url"]').fill("https://example.org/correction");
  await evidenceForm.getByRole("button", { name: "Adicionar evidência", exact: true }).click();
  await submitForm(page, 'form[action$="/move/COMPLETED/"]', { completion_notes: "Registros revisados e comprovados" }, "Concluir providência");
  await submitForm(page, 'form[action$="/responses/submit/"]', { response_text: "As providências foram concluídas; seguem os registros" }, "Submeter nova versão");
  const extension = await mutate(page, "post", "finding-extensions/", { finding: findingId, kind: "RESPONSE", requested_due_date: day(15), justification: "Prazo adicional para protocolo" }, 201);
  await session(page, "carla.conformidade");
  await page.goto(url);
  await submitForm(page, 'form[action*="/finding-responses/"][action$="/approve/"]', { notes: "Resposta validada" }, "Aprovar resposta");
  await submitForm(page, 'form[action*="/finding-responses/"][action$="/send/"]', { delivery_reference: "PROTOCOLO-ACHADO" }, "Registrar envio");
  await expect(page.locator(".ui-alert-danger")).toContainText("prorrogação pendente");
  await mutate(page, "post", `finding-extensions/${extension.id}/approve/`, {});
  await page.reload();
  await submitForm(page, 'form[action*="/finding-responses/"][action$="/send/"]', { delivery_reference: "PROTOCOLO-ACHADO" }, "Registrar envio");
  await expect(page.locator('form[action*="/findings/"][action*="/move/"]')).toHaveCount(0);
  await mutate(page, "patch", `findings/${findingId}/`, { severity: "LOW" });
  await mutate(page, "post", `external-audits/${engagement.id}/close/`, {});
  await mutate(page, "post", `audit-reports/${reportId}/findings/`, { reference: `LATE-${suffix}`, title: "Achado tardio", description: "Auditoria encerrada" }, 400, true);
});

test("inherited control exceptions require future validity and another manager's decision", async ({ page }) => {
  await session(page, "bruno.governanca");
  const { program: seedProgram } = await seed(page);
  const parent = (await list(page, "programs")).find(item => item.id === seedProgram.parent);
  const parentBaseline = await page.request.get(API + `baselines/${parent.current_baseline}/`);
  const { release } = await parentBaseline.json();
  const program = await mutate(page, "post", "programs/", { code: `EXC-${unique()}`, name: "Exceção de aceitação", unit: seedProgram.unit, parent: parent.id }, 201);
  const adoption = await mutate(page, "post", `programs/${program.id}/adopt/`, { release, parent_revision: parent.current_baseline, semver: "1.0.0" }, 201);
  const control = (await list(page, "program-controls")).find(item => item.baseline === adoption.baseline.id && item.inherited);
  expect(control).toBeTruthy();
  await page.goto(WEB + `program-controls/${control.id}/exceptions/create/`);
  await page.locator('[name="justification"]').fill("Dependência temporária documentada");
  await page.locator('[name="compensating_controls"]').fill("Monitoramento diário e revisão manual");
  await page.locator('[name="valid_until"]').fill(day(-1));
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page.locator(".error-summary")).toContainText("futura");
  await page.locator('[name="valid_until"]').fill(day(30));
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/programs/${program.id}/$`));
  const exception = (await list(page, "exceptions")).find(item => item.program_control === control.id);
  expect(exception.status).toBe("REQUESTED");
  await mutate(page, "post", `exceptions/${exception.id}/approve/`, {}, 403);
  await session(page, "operator.local");
  const approved = await mutate(page, "post", `exceptions/${exception.id}/approve/`, { notes: "Controles compensatórios aprovados por prazo limitado" });
  expect(approved.status).toBe("APPROVED");
  await mutate(page, "post", `exceptions/${exception.id}/reject/`, {}, 400);
  await page.goto(WEB + `programs/${program.id}/`);
  await expect(page.locator("main")).toContainText("Aprovada");
});
