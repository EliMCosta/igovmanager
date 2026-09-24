const { expect, test } = require("@playwright/test");

const {
  apiList,
  csrfToken,
  login,
  paginatedResults,
  resetSession,
  reveal,
} = require("./helpers");

async function apiMutation(page, method, url, data, expectedStatus = 200) {
  const csrf = await csrfToken(page);
  const response = await page.request[method](url, {
    data,
    headers: { "X-CSRFToken": csrf },
  });
  const body = await response.json();
  expect(
    response.status(),
    `${method.toUpperCase()} ${url}: ${JSON.stringify(body)}`,
  ).toBe(expectedStatus);
  return body;
}

function relativeDate(days) {
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: "America/Sao_Paulo",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(new Date(Date.now() + days * 86_400_000));
}

async function expectPublishedPlan(page, plan) {
  const publicResponse = await page.goto(`/planning/${plan.slug}/`);
  expect(publicResponse.status()).toBe(200);
  await expect(page.getByRole("heading", { name: plan.title })).toBeVisible();
  const download = await page.request.get(
    `/planning/${plan.slug}/download/`,
  );
  expect(download.status()).toBe(200);
  expect(download.headers()["content-type"]).toContain("application/pdf");
}

test("dataset exposes valid states across all core workflows", async ({
  page,
}) => {
  await login(page, "operator.local");
  const scenarios = [
    ["/manage/portfolio/services/", "Citizen Service Portal"],
    ["/manage/portfolio/processes/", "ACE-OPS"],
    ["/manage/portfolio/contracts/", "ACE-001"],
    ["/manage/management/strategy/ict-objectives/", "Improve digital service reliability"],
    ["/manage/management/strategy/", "ACE-PETIPDTI-2026"],
    ["/manage/management/risks/", "ACE-RISK-01"],
    ["/manage/governance/guiding-documents/", "PAD-ARQ-ACE-02"],
    ["/manage/management/changes/", "CHG-ACE-001"],
    ["/manage/management/continuity/", "ACE-PCN-01"],
    ["/manage/management/suppliers/assessments/", "Public Cloud"],
    ["/manage/management/compliance/catalog/", "SCF 2026.2"],
    ["/manage/management/compliance/campaigns/?q=Quarterly+critical+control+campaign", "Quarterly critical control campaign"],
    [
      "/manage/management/compliance/assessments/?q=Quarterly+critical+control+campaign",
      "Quarterly critical control campaign",
    ],
    ["/manage/management/compliance/external-audits/?q=AUD-EXT-ACE-01", "AUD-EXT-ACE-01"],
    ["/manage/management/compliance/findings/", "ACH-ACE-002"],
    ["/manage/operation/imports/", "acceptance-contracts.csv"],
    ["/manage/operation/exports/", "govtic-contracts"],
  ];
  for (const [url, content] of scenarios) {
    const response = await page.goto(url);
    expect(response.status(), url).toBe(200);
    await expect(
      page.getByText(content, { exact: false }).filter({ visible: true }).first(),
      url,
    ).toBeVisible();
  }
});

test("architect creates and edits services within TIC scope", async ({ page }) => {
  const suffix = Date.now().toString(36);
  const name = `[PW] Serviço de aceite ${suffix}`;
  await login(page, "diego.arquiteto");
  await page.goto("/manage/portfolio/services/create/");
  await page.getByLabel("Nome").fill(name);
  await page.getByLabel("Tipo de serviço").selectOption("TECHNICAL");
  await page
    .getByLabel("Descrição")
    .fill("Criado pelo fluxo real do Playwright.");
  await (await reveal(page.locator("#id_unit")))
    .selectOption({ label: "TIC — Tecnologia da Informação e Comunicação" });
  await page.getByRole("button", { name: "Salvar" }).click();
  await expect(page.getByRole("heading", { name, exact: true })).toBeVisible();
  await page.getByRole("link", { name: "Editar" }).click();
  await page
    .getByLabel("Descrição")
    .fill("Criado e editado pelo fluxo real do Playwright.");
  await page.getByRole("button", { name: "Salvar" }).click();
  await expect(
    page.getByText("Criado e editado pelo fluxo real do Playwright."),
  ).toBeVisible();
});

test("publication supports submission, return, and approval with segregation", async ({
  page,
}) => {
  const suffix = Date.now().toString(36);
  const title = `[PW] Transparência de aceite ${suffix}`;
  await login(page, "gina.editorial");
  await page.goto("/manage/operation/pages/create/");
  await page.getByLabel("Título").fill(title);
  await page
    .getByLabel("Identificador da URL")
    .fill(`pw-transparencia-${suffix}`);
  await page
    .getByRole("textbox", { name: "Conteúdo obrigatório", exact: true })
    .fill("Conteúdo criado para validar o fluxo editorial ponta a ponta.");
  await page.getByRole("button", { name: "Salvar" }).click();

  const row = page.getByRole("row").filter({ hasText: title });
  await row.getByRole("button", { name: "Preparar publicação" }).click();
  const publicationUrl = page.url();
  const submission = page.locator(".workflow-action").filter({
    has: page.locator('form[action$="/send/"]'),
  });
  const reviewer = submission.locator('select[name="reviewer"]');
  await expect(reviewer).not.toContainText("Gina Editorial");
  await submission.locator("summary").click();
  await reviewer.selectOption({ label: "Joao Multifuncao" });
  await submission.locator("form").getByRole("button").click();
  await expect(
    page.getByText("Em revisão", { exact: false }).first(),
  ).toBeVisible();

  await resetSession(page);
  await login(page, "joao.multifuncao");
  await page.goto(publicationUrl);
  await page.getByText("Devolver", { exact: true }).click();
  await page
    .getByLabel("Motivo da devolução")
    .fill("Complementar a linguagem de transparência.");
  await page.getByRole("button", { name: "Confirmar devolução" }).click();
  await expect(
    page.getByText("Devolvida", { exact: false }).first(),
  ).toBeVisible();

  await resetSession(page);
  await login(page, "gina.editorial");
  await page.goto(publicationUrl);
  await submission.locator("summary").click();
  await reviewer.selectOption({ label: "Joao Multifuncao" });
  await submission.locator("form").getByRole("button").click();

  await resetSession(page);
  await login(page, "joao.multifuncao");
  await page.goto(publicationUrl);
  page.once("dialog", (dialog) => dialog.accept());
  await page.getByRole("button", { name: "Aprovar e publicar" }).click();
  await expect(
    page.getByText("Publicada", { exact: false }).first(),
  ).toBeVisible();
});

test("approved planning passes editorial publication in the browser", async ({ page }) => {
  test.setTimeout(120000);
  page.on("dialog", dialog => dialog.accept());
  await login(page, "operator.local");
  const cycles = await apiList(page, "/api/v1/management/planning/");
  const cycle = cycles.find(item => item.code === "ACE-PETIPDTI-2026");
  const plans = await apiList(page, "/api/v1/management/planning/plans/");
  const plan = plans.find(item => item.cycle === cycle.id);
  expect(plan.current_revision).toBeTruthy();
  const users = await apiList(page, "/api/v1/settings/users/");
  const publisher = users.find(item => item.username === "joao.multifuncao");
  const response = await page.goto(`/manage/management/planning/cycles/${cycle.id}/?tab=versions`);
  expect(response.status()).toBe(200);
  await page.locator(`form[action*="/PLAN/${plan.id}/"] button`).click();
  await expect(page.getByRole("heading", { name: "Prévia pública", exact: true })).toBeVisible();
  const submission = page.locator(".workflow-action").filter({
    has: page.locator('form[action$="/send/"]'),
  });
  await submission.locator("summary").click();
  await submission.locator('select[name="reviewer"]').selectOption(String(publisher.id));
  await submission.locator("form").getByRole("button").click();
  const reviewUrl = page.url();
  await resetSession(page);
  await login(page, "joao.multifuncao");
  await page.goto(reviewUrl);
  await page.getByRole("button", { name: "Aprovar e publicar", exact: true }).click();
  await expect(page.locator(".content-heading")).toContainText("Publicado");
  await expectPublishedPlan(page, plan);
});

test("contract review supports creation, editing, return, and independent approval", async ({
  page,
}) => {
  const suffix = Date.now().toString(36);
  await login(page, "elena.contratos");
  const contracts = await apiList(page, "/api/v1/portfolio/contracts/");
  const seedContract = contracts.find((item) => item.number === "ACE-001");
  const seedReviews = await apiList(page, "/api/v1/portfolio/contract-performance-reviews/");
  const seedReview = seedReviews.find(
    (item) => item.reviewer && item.state === "APPROVED",
  );
  expect(seedContract).toBeTruthy();
  expect(seedReview).toBeTruthy();

  const contract = await apiMutation(
    page,
    "post",
    "/api/v1/portfolio/contracts/",
    {
      number: `PW-${suffix}`,
      year: new Date().getFullYear(),
      object: "Contrato criado pelo fluxo de aceitação do Playwright.",
      supplier: seedContract.supplier,
      unit: seedContract.unit,
      status: "NORMAL",
      phase: "EXECUTION",
      procurement_process: `PW-CONTRATACAO-${suffix}`,
      payment_process: `PW-PAGAMENTO-${suffix}`,
      active: true,
      notes: "Rascunho contratual do teste de aceitação.",
    },
    201,
  );
  const editedContract = await apiMutation(
    page,
    "patch",
    `/api/v1/portfolio/contracts/${contract.id}/`,
    {
      notes: "Contrato criado e editado pelo teste de aceitação.",
    },
  );
  expect(editedContract.notes).toContain("criado e editado");

  const review = await apiMutation(
    page,
    "post",
    "/api/v1/portfolio/contract-performance-reviews/",
    {
      contract: contract.id,
      reference_month: `${new Date().getFullYear()}-01-01`,
      summary: "Fiscalização contratual criada pelo Playwright.",
      gross_amount: "1000.00",
      recommendation: "ACCEPT",
      evidence_url: "https://evidencias.example.invalid/playwright-contrato",
      measurements: [],
    },
    201,
  );
  const submitted = await apiMutation(
    page,
    "post",
    `/api/v1/portfolio/contract-performance-reviews/${review.id}/submit/`,
    { reviewer: seedReview.reviewer },
  );
  expect(submitted.state).toBe("REVIEW");

  const csrf = await csrfToken(page);
  const selfApproval = await page.request.post(
    `/api/v1/portfolio/contract-performance-reviews/${review.id}/approve/`,
    { data: {}, headers: { "X-CSRFToken": csrf } },
  );
  expect([400, 403]).toContain(selfApproval.status());

  await resetSession(page);
  await login(page, "joao.multifuncao");
  const returned = await apiMutation(
    page,
    "post",
    `/api/v1/portfolio/contract-performance-reviews/${review.id}/return/`,
    { reason: "Anexar a memória de cálculo da fiscalização." },
  );
  expect(returned.state).toBe("RETURNED");

  await resetSession(page);
  await login(page, "elena.contratos");
  await apiMutation(
    page,
    "post",
    `/api/v1/portfolio/contract-performance-reviews/${review.id}/submit/`,
    {
      reviewer: seedReview.reviewer,
    },
  );
  await resetSession(page);
  await login(page, "joao.multifuncao");
  const approved = await apiMutation(
    page,
    "post",
    `/api/v1/portfolio/contract-performance-reviews/${review.id}/approve/`,
    {},
  );
  expect(approved.state).toBe("APPROVED");
});

test("continuity supports return and segregated decisions", async ({
  page,
}) => {
  const suffix = Date.now().toString(36);
  await login(page, "diego.arquiteto");
  const plans = await apiList(page, "/api/v1/management/continuity/plans/");
  const seedPlan = plans.find((item) => item.code === "ACE-PCN-02");
  expect(seedPlan).toBeTruthy();
  const plan = await apiMutation(
    page,
    "post",
    "/api/v1/management/continuity/plans/",
    {
      code: `PW-PCN-${suffix}`,
      title: "Plano de continuidade criado pelo Playwright",
      service: seedPlan.service,
      process: seedPlan.process,
      unit: seedPlan.unit,
      owner: seedPlan.owner,
      strategy: seedPlan.strategy,
      activation_criteria:
        "Indisponibilidade confirmada durante o teste de aceitação.",
      recovery_procedure:
        "Ativar o contingenciamento e validar as dependências.",
      dependencies: "Identidade, rede e banco de dados.",
      communication_plan:
        "Comunicar responsáveis e registrar a linha do tempo.",
      document_url: "https://continuidade.example.invalid/playwright",
      next_review: relativeDate(180),
    },
    201,
  );
  await apiMutation(
    page,
    "post",
    `/api/v1/management/continuity/plans/${plan.id}/submit/`,
    {
      reviewer: seedPlan.reviewer,
    },
  );

  await resetSession(page);
  await login(page, "bruno.governanca");
  const returnedPlan = await apiMutation(
    page,
    "post",
    `/api/v1/management/continuity/plans/${plan.id}/return/`,
    { reason: "Detalhar a ordem de recuperação das dependências." },
  );
  expect(returnedPlan.status).toBe("RETURNED");
  await resetSession(page);
  await login(page, "diego.arquiteto");
  await apiMutation(
    page,
    "post",
    `/api/v1/management/continuity/plans/${plan.id}/submit/`,
    {
      reviewer: seedPlan.reviewer,
    },
  );
  await resetSession(page);
  await login(page, "bruno.governanca");
  const approvedPlan = await apiMutation(
    page,
    "post",
    `/api/v1/management/continuity/plans/${plan.id}/approve/`,
    {},
  );
  expect(approvedPlan.status).toBe("APPROVED");

});

test("changes support return and segregated decisions", async ({ page }) => {
  const suffix = Date.now().toString(36);
  await login(page, "diego.arquiteto");
  const changes = await apiList(page, "/api/v1/management/changes/");
  const seedChange = changes.find(
    (item) => item.external_reference === "CHG-ACE-002",
  );
  expect(seedChange).toBeTruthy();
  const plannedStart = new Date(Date.now() + 10 * 86_400_000);
  const plannedEnd = new Date(plannedStart.getTime() + 3 * 3_600_000);
  const change = await apiMutation(
    page,
    "post",
    "/api/v1/management/changes/",
    {
      external_reference: `PW-CHG-${suffix}`,
      title: "Mudança operacional criada pelo Playwright",
      description:
        "Atualizar um componente com janela e reversão documentadas.",
      planned_start: plannedStart.toISOString(),
      planned_end: plannedEnd.toISOString(),
      likelihood: 2,
      unit: seedChange.unit,
      change_type: seedChange.change_type,
      owner: seedChange.owner,
      requester: seedChange.requester,
      target_nodes: seedChange.target_nodes,
      glpi_url:
        "https://glpi.example.invalid/front/change.form.php?id=playwright",
    },
    201,
  );
  await apiMutation(
    page,
    "post",
    `/api/v1/management/changes/${change.id}/submit/`,
    {
      reviewer: seedChange.decision_reviewer,
    },
  );
  await resetSession(page);
  await login(page, "bruno.governanca");
  const returnedChange = await apiMutation(
    page,
    "post",
    `/api/v1/management/changes/${change.id}/return/`,
    { reason: "Explicitar a verificação pós-mudança." },
  );
  expect(returnedChange.status).toBe("RETURNED");
  await resetSession(page);
  await login(page, "diego.arquiteto");
  await apiMutation(
    page,
    "post",
    `/api/v1/management/changes/${change.id}/submit/`,
    {
      reviewer: seedChange.decision_reviewer,
    },
  );
  await resetSession(page);
  await login(page, "bruno.governanca");
  const approvedChange = await apiMutation(
    page,
    "post",
    `/api/v1/management/changes/${change.id}/approve/`,
    { notes: "Janela, impacto e reversão validados pela governança." },
  );
  expect(approvedChange.status).toBe("APPROVED");
});

test("first and second lines complete an SCF campaign with intermediate return", async ({
  page,
}) => {
  const suffix = Date.now().toString(36);
  await login(page, "bruno.governanca");
  const seedAssessments = await apiList(
    page,
    "/api/v1/management/compliance/assessments/",
  );
  const seedAssessment = seedAssessments.find(
    (item) => item.risks.length > 0,
  );
  const campaigns = await apiList(page, "/api/v1/management/compliance/campaigns/");
  const seedCampaign = campaigns.find(
    (item) => item.id === seedAssessment?.campaign,
  );
  expect(seedAssessment).toBeTruthy();
  expect(seedCampaign).toBeTruthy();
  const campaign = await apiMutation(
    page,
    "post",
    "/api/v1/management/compliance/campaigns/",
    {
      program: seedCampaign.program,
      name: `[PW] Campanha SCF ${suffix}`,
      starts_on: relativeDate(0),
      due_date: relativeDate(30),
      controls: [seedAssessment.program_control],
      reviewer: seedAssessment.reviewer,
    },
    201,
  );
  const assessments = await apiList(page, "/api/v1/management/compliance/assessments/");
  const assessment = assessments.find((item) => item.campaign === campaign.id);
  expect(assessment).toBeTruthy();

  await resetSession(page);
  await login(page, "diego.arquiteto");
  const inProgress = await apiMutation(
    page,
    "patch",
    `/api/v1/management/compliance/assessments/${assessment.id}/`,
    {
      result: "NAO_CONFORME",
      actual_maturity: 1,
      justification:
        "O teste de aceitação encontrou execução incompleta do controle.",
    },
  );
  for (const execution of inProgress.tests) {
    await apiMutation(
      page,
      "patch",
      `/api/v1/management/compliance/test-executions/${execution.id}/`,
      {
        result: "FAIL",
        notes: "A amostra do Playwright identificou uma falha controlada.",
      },
    );
  }
  expect(seedAssessment.risks.length).toBeGreaterThan(0);
  await apiMutation(page, "patch", `/api/v1/management/compliance/assessments/${assessment.id}/`, { risks: seedAssessment.risks });
  const submitted = await apiMutation(
    page,
    "post",
    `/api/v1/management/compliance/assessments/${assessment.id}/submit/`,
    {},
  );
  expect(submitted.state).toBe("SUBMETIDA");
  const csrf = await csrfToken(page);
  const selfApproval = await page.request.post(
    `/api/v1/management/compliance/assessments/${assessment.id}/approve/`,
    {
      data: { notes: "Tentativa deliberada de autoaprovação." },
      headers: { "X-CSRFToken": csrf },
    },
  );
  expect([400, 403]).toContain(selfApproval.status());

  await resetSession(page);
  await login(page, "carla.conformidade");
  const returned = await apiMutation(
    page,
    "post",
    `/api/v1/management/compliance/assessments/${assessment.id}/return/`,
    { notes: "Complementar a justificativa da amostra." },
  );
  expect(returned.state).toBe("DEVOLVIDA");
  await resetSession(page);
  await login(page, "diego.arquiteto");
  await apiMutation(
    page,
    "post",
    `/api/v1/management/compliance/assessments/${assessment.id}/submit/`,
    {},
  );
  await resetSession(page);
  await login(page, "carla.conformidade");
  const approved = await apiMutation(
    page,
    "post",
    `/api/v1/management/compliance/assessments/${assessment.id}/approve/`,
    { notes: "Não conformidade confirmada e encaminhada para tratamento." },
  );
  expect(approved.state).toBe("APROVADA");
});

test("second line, inspectors, and auditors view results and private attachments", async ({
  page,
}) => {
  await login(page, "carla.conformidade");
  await page.goto("/manage/management/compliance/assessments/");
  await expect(
    page.getByText("Não conforme", { exact: false }).first(),
  ).toBeVisible();
  await expect(
    page.getByRole("cell", { name: "Aprovada", exact: true }).first(),
  ).toBeVisible();
  await page.goto("/manage/management/compliance/evidence/?q=Control+sample+record");
  await expect(page.getByRole("table").getByText("Control sample record", { exact: true })).toBeVisible();
  await page.goto("/manage/management/compliance/audit-reports/?q=REL-EXT-ACE-01");
  await expect(page.getByRole("table").getByRole("link", { name: /^REL-EXT-ACE-01 —/ })).toBeVisible();

  await resetSession(page);
  await login(page, "elena.contratos");
  await page.goto("/manage/portfolio/contracts/");
  await page.getByRole("link", { name: /ACE-001/ }).click();
  await expect(
    page.getByText("Monthly availability report"),
  ).toBeVisible();
  await expect(
    page.getByText("Aceitar com dedução", { exact: true }),
  ).toBeVisible();
});
