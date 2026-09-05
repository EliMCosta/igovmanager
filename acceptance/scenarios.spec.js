const { expect, test } = require("@playwright/test");

const {
  csrfToken,
  login,
  paginatedResults,
  resetSession,
} = require("./helpers");

async function apiList(page, url) {
  const response = await page.request.get(url);
  expect(response.status(), url).toBe(200);
  return paginatedResults(await response.json());
}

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
  const publicResponse = await page.goto(`/planejamento/${plan.slug}/`);
  expect(publicResponse.status()).toBe(200);
  await expect(page.getByRole("heading", { name: plan.title })).toBeVisible();
  const download = await page.request.get(
    `/planejamento/${plan.slug}/download/`,
  );
  expect(download.status()).toBe(200);
  expect(download.headers()["content-type"]).toContain("application/pdf");
}

test("dataset expõe estados válidos de todos os fluxos centrais", async ({
  page,
}) => {
  await login(page, "admin.local");
  const scenarios = [
    ["/gestao/servicos/", "Portal de Serviços ao Cidadão"],
    ["/gestao/processos/", "ACE-OPS"],
    ["/gestao/contratos/", "ACE-001"],
    ["/gestao/governanca/planejamento/objetivos-tic/", "Elevar a confiabilidade"],
    ["/gestao/governanca/planejamento/", "ACE-PETIPDTI-2026"],
    ["/gestao/governanca/riscos/", "ACE-RISK-01"],
    ["/gestao/governanca/documentos-direcionadores/", "PAD-ARQ-ACE-02"],
    ["/gestao/governanca/mudancas/", "CHG-ACE-001"],
    ["/gestao/governanca/continuidade/", "ACE-PCN-01"],
    ["/gestao/governanca/fornecedores/avaliacoes/", "Nuvem Pública"],
    ["/gestao/conformidade/catalogo/", "SCF 2026.2"],
    ["/gestao/conformidade/campanhas/", "Campanha trimestral"],
    [
      "/gestao/conformidade/avaliacoes/",
      "Campanha trimestral de controles críticos",
    ],
    ["/gestao/conformidade/auditorias-externas/", "AUD-EXT-ACE-01"],
    ["/gestao/conformidade/achados/", "ACH-ACE-002"],
    ["/gestao/importacoes/", "contratos-ace.csv"],
    ["/gestao/exportacoes/", "contratos-govtic"],
  ];
  for (const [url, content] of scenarios) {
    const response = await page.goto(url);
    expect(response.status(), url).toBe(200);
    await expect(
      page.getByText(content, { exact: false }).first(),
      url,
    ).toBeVisible();
  }
});

test("arquiteto cria e edita serviço no escopo TIC", async ({ page }) => {
  const suffix = Date.now().toString(36);
  const name = `[PW] Serviço de aceite ${suffix}`;
  await login(page, "diego.arquiteto");
  await page.goto("/gestao/servicos/novo/");
  await page.getByLabel("Nome").fill(name);
  await page.getByLabel("Tipo de serviço").selectOption("TECHNICAL");
  await page
    .getByLabel("Descrição")
    .fill("Criado pelo fluxo real do Playwright.");
  await page
    .locator("#id_unit")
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

test("publicação percorre submissão, devolução e aprovação com separação de funções", async ({
  page,
}) => {
  const suffix = Date.now().toString(36);
  const title = `[PW] Transparência de aceite ${suffix}`;
  await login(page, "gina.editorial");
  await page.goto("/gestao/paginas/nova/");
  await page.getByLabel("Título").fill(title);
  await page
    .getByLabel("Identificador da URL")
    .fill(`pw-transparencia-${suffix}`);
  await page
    .getByLabel("Conteúdo")
    .fill("Conteúdo criado para validar o fluxo editorial ponta a ponta.");
  await page.getByRole("button", { name: "Salvar" }).click();

  const row = page.getByRole("row").filter({ hasText: title });
  await row.getByRole("button", { name: "Preparar publicação" }).click();
  const publicationUrl = page.url();
  const reviewer = page.locator('select[name="reviewer"]').first();
  await expect(reviewer).not.toContainText("Gina Editorial");
  await page.getByText("Enviar para revisão", { exact: true }).click();
  await reviewer.selectOption({ label: "Joao Multifuncao" });
  await page.getByRole("button", { name: "Confirmar envio" }).click();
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
  await page.getByText("Enviar para revisão", { exact: true }).click();
  await page
    .locator('select[name="reviewer"]')
    .first()
    .selectOption({ label: "Joao Multifuncao" });
  await page.getByRole("button", { name: "Confirmar envio" }).click();

  await resetSession(page);
  await login(page, "joao.multifuncao");
  await page.goto(publicationUrl);
  page.once("dialog", (dialog) => dialog.accept());
  await page.getByRole("button", { name: "Aprovar e publicar" }).click();
  await expect(
    page.getByText("Publicada", { exact: false }).first(),
  ).toBeVisible();
});

test("planejamento vigente percorre elaboração, três portas e publicação", async ({
  page,
}, testInfo) => {
  test.setTimeout(120_000);
  const suffix = `${testInfo.project.name}-${Date.now().toString(36)}`
    .replace(/[^a-z0-9-]/gi, "-")
    .toUpperCase();
  const startDate = "2026-01-01";
  const endDate = "2027-12-31";

  await login(page, "admin.local");
  const users = await apiList(page, "/api/v1/configuracoes/usuarios/");
  const admin = users.find((item) => item.username === "admin.local");
  const bruno = users.find((item) => item.username === "bruno.governanca");
  const joao = users.find((item) => item.username === "joao.multifuncao");
  expect(admin).toBeTruthy();
  expect(bruno).toBeTruthy();
  expect(joao).toBeTruthy();
  const seedCycles = await apiList(page, "/api/v1/governanca/planejamento/");
  expect(seedCycles).toHaveLength(1);
  const cycle = seedCycles.find((item) => item.code === "ACE-PETIPDTI-2026");
  expect(cycle).toBeTruthy();
  const plans = await apiList(page, "/api/v1/governanca/planejamento/planos/");
  const plan = plans.find((item) => item.cycle === cycle.id);
  expect(plan).toBeTruthy();
  if (plan.current_revision) {
    await expectPublishedPlan(page, plan);
    return;
  }

  const foundations = await apiList(
    page,
    "/api/v1/governanca/planejamento/revisoes-base/",
  );
  const foundation = foundations.find((item) => item.cycle === cycle.id);
  expect(foundation).toBeTruthy();
  const sourceDocuments = await apiList(
    page,
    "/api/v1/governanca/planejamento/documentos-direcionadores/",
  );
  const sourceDocument = sourceDocuments.find(
    (item) => item.foundation === foundation.id,
  );
  expect(sourceDocument).toBeTruthy();
  const institutionalObjectives = await apiList(
    page,
    "/api/v1/governanca/documentos-direcionadores/objetivos-institucionais-versoes/",
  );
  const institutionalObjective = institutionalObjectives.find(
    (item) => item.document_revision === sourceDocument.document_revision,
  );
  expect(institutionalObjective).toBeTruthy();
  expect(institutionalObjective.code).toBe("OEI-01");

  await resetSession(page);
  await login(page, "bruno.governanca");
  await apiMutation(
    page,
    "post",
    `/api/v1/governanca/planejamento/revisoes-base/${foundation.id}/submeter-plano-trabalho/`,
    { recorder: admin.id },
  );

  await resetSession(page);
  await login(page, "admin.local");
  await apiMutation(
    page,
    "post",
    `/api/v1/governanca/planejamento/revisoes-base/${foundation.id}/decidir-plano-trabalho/`,
    {
      outcome: "APPROVED",
      reference: `ATA-TRABALHO-${suffix}`,
      decided_on: startDate,
      opinion: "Plano de trabalho aprovado.",
      evidence_url: `https://atas.example.invalid/${suffix}/trabalho`,
    },
  );

  await resetSession(page);
  await login(page, "bruno.governanca");
  const criterion = await apiMutation(
    page,
    "post",
    "/api/v1/governanca/planejamento/criterios/",
    {
      foundation: foundation.id,
      code: "VALOR",
      name: "Valor público",
      description: "Impacto nos resultados institucionais.",
      weight: "100.00",
      sort_order: 10,
      visibility: "PUBLIC",
    },
    201,
  );
  const campaigns = await apiList(
    page,
    "/api/v1/governanca/planejamento/campanhas/",
  );
  const campaign = campaigns.find((item) => item.foundation === foundation.id);
  expect(campaign).toBeTruthy();
  await apiMutation(
    page,
    "post",
    `/api/v1/governanca/planejamento/revisoes-base/${foundation.id}/abrir-campanha/`,
    {},
  );
  const needs = await apiList(
    page,
    "/api/v1/governanca/planejamento/necessidades/",
  );
  const need = needs.find((item) => item.campaign === campaign.id);
  expect(need).toBeTruthy();

  await resetSession(page);
  await login(page, "katia.tic");
  await apiMutation(
    page,
    "post",
    `/api/v1/governanca/planejamento/necessidades/${need.id}/submeter/`,
    {},
  );
  await resetSession(page);
  await login(page, "bruno.governanca");
  await apiMutation(
    page,
    "post",
    `/api/v1/governanca/planejamento/necessidades/${need.id}/triar/`,
    { outcome: "ACCEPTED" },
  );
  await apiMutation(
    page,
    "post",
    `/api/v1/governanca/planejamento/revisoes-base/${foundation.id}/encerrar-campanha/`,
    {},
  );
  await apiMutation(
    page,
    "post",
    `/api/v1/governanca/planejamento/necessidades/${need.id}/pontuar/`,
    {
      scores: {
        [criterion.code]: {
          value: 5,
          rationale: "Impacto institucional elevado.",
        },
      },
    },
  );
  await apiMutation(
    page,
    "post",
    `/api/v1/governanca/planejamento/revisoes-base/${foundation.id}/consolidar-campanha/`,
    {},
  );

  await resetSession(page);
  await login(page, "bruno.governanca");
  await apiMutation(
    page,
    "post",
    `/api/v1/governanca/planejamento/revisoes-base/${foundation.id}/submeter-inventario/`,
    { recorder: admin.id },
  );

  await resetSession(page);
  await login(page, "admin.local");
  await apiMutation(
    page,
    "post",
    `/api/v1/governanca/planejamento/revisoes-base/${foundation.id}/decidir-inventario/`,
    {
      outcome: "APPROVED",
      reference: `ATA-INVENTARIO-${suffix}`,
      decided_on: startDate,
      opinion: "Inventário consolidado aprovado.",
      evidence_url: `https://atas.example.invalid/${suffix}/inventario`,
    },
  );

  await resetSession(page);
  await login(page, "bruno.governanca");
  const revision = await apiMutation(
    page,
    "post",
    "/api/v1/governanca/planejamento/revisoes-planos/",
    {
      plan: plan.id,
      foundation: foundation.id,
      start_date: startDate,
      end_date: endDate,
      next_review: "2027-01-01",
      presentation: "Planejamento consolidado orientado a valor.",
      introduction: "Estratégia, ações, recursos e riscos integrados.",
      terms_and_abbreviations: "TIC — Tecnologia da Informação e Comunicação.",
      narrative_visibility: "PUBLIC",
    },
    201,
  );
  const objective = await apiMutation(
    page,
    "post",
    "/api/v1/governanca/planejamento/objetivos-tic-versoes/",
    {
      plan_revision: revision.id,
      new_code: `OBJ-${suffix}`,
      title: "Elevar a confiabilidade digital",
      description: "Reduzir interrupções relevantes.",
      target_description: "Atingir disponibilidade de 99,9%.",
      start_date: startDate,
      target_date: relativeDate(180),
      owner: admin.id,
      services: [],
      processes: [],
      visibility: "PUBLIC",
      sort_order: 10,
    },
    201,
  );
  await apiMutation(
    page,
    "post",
    "/api/v1/governanca/planejamento/alinhamentos-oei-oetic/",
    {
      ict_objective_version: objective.id,
      institutional_objective_version: institutionalObjective.id,
      contribution:
        "O OETIC converte o resultado institucional em disponibilidade mensurável.",
      visibility: "PUBLIC",
      sort_order: 10,
    },
    201,
  );
  await resetSession(page);
  await login(page, "admin.local");
  const referenceValues = await apiList(
    page,
    "/api/v1/configuracoes/listas/",
  );
  const indicatorUnit = referenceValues.find(
    (item) => item.kind === "INDICATOR_UNIT" && item.code === "PERCENT",
  );
  expect(indicatorUnit).toBeTruthy();
  const canonicalIndicator = await apiMutation(
    page,
    "post",
    "/api/v1/governanca/indicadores/",
    {
      code: `IND-${suffix}`,
      name: "Disponibilidade",
      description: "Disponibilidade dos serviços críticos.",
      unit: null,
      owner: admin.id,
      objective: objective.objective,
      unit_of_measure: indicatorUnit.id,
      management_level: "STRATEGIC",
      nature: "OUTCOME",
      calculation_method: "Minutos disponíveis sobre minutos previstos.",
      direction: "AT_LEAST",
      target_value: "99.9000",
      warning_value: "99.0000",
      periodicity: cycle.monitoring_cadence,
      deduction_rule: "",
      weight: "100.00",
      active: true,
    },
    201,
  );
  await resetSession(page);
  await login(page, "bruno.governanca");
  const indicator = await apiMutation(
    page,
    "post",
    "/api/v1/governanca/planejamento/compromissos-indicadores/",
    {
      plan_revision: revision.id,
      objective: objective.id,
      indicator: canonicalIndicator.id,
      baseline_value: "99.0000",
      target_value: "99.9000",
      target_date: relativeDate(90),
      visibility: "PUBLIC",
      sort_order: 10,
    },
    201,
  );
  const goal = await apiMutation(
    page,
    "post",
    "/api/v1/governanca/planejamento/metas/",
    {
      plan_revision: revision.id,
      code: "META-001",
      title: "Aumentar disponibilidade",
      description: "Meta tática do período.",
      target_description: "Atingir 99,9%.",
      target_date: relativeDate(120),
      owner: admin.id,
      strategic_objective: objective.id,
      indicator_commitments: [indicator.id],
      visibility: "PUBLIC",
      sort_order: 10,
    },
    201,
  );
  const action = await apiMutation(
    page,
    "post",
    "/api/v1/governanca/planejamento/acoes/",
    {
      plan_revision: revision.id,
      goal: goal.id,
      code: "ACAO-001",
      title: "Implantar redundância",
      description: "Eliminar pontos únicos de falha.",
      owner: admin.id,
      planned_start: startDate,
      planned_end: relativeDate(100),
      baseline_status: "PLANNED",
      baseline_progress_percent: 0,
      estimated_cost: "100000.00",
      needs: [need.id],
      services: [],
      processes: [],
      contracts: [],
      governance_risks: [],
      linked_indicators: [],
      visibility: "PUBLIC",
      sort_order: 10,
    },
    201,
  );
  await apiMutation(
    page,
    "post",
    "/api/v1/governanca/planejamento/pessoal/",
    {
      plan_revision: revision.id,
      code: "PES-001",
      title: "Capacitar equipe",
      competency_gap: "Operação resiliente.",
      planned_response: "Treinamento prático.",
      owner: admin.id,
      due_date: relativeDate(80),
      estimated_people: 2,
      visibility: "PUBLIC",
      sort_order: 10,
    },
    201,
  );
  await apiMutation(
    page,
    "post",
    "/api/v1/governanca/planejamento/orcamento/",
    {
      plan_revision: revision.id,
      action: action.id,
      fiscal_year: new Date().getFullYear(),
      category: "Infraestrutura",
      funding_source: "Orçamento institucional",
      planned_amount: "100000.00",
      notes: "Previsão inicial.",
      visibility: "PUBLIC",
      sort_order: 10,
    },
    201,
  );
  await apiMutation(
    page,
    "post",
    "/api/v1/governanca/planejamento/fatores-criticos/",
    {
      plan_revision: revision.id,
      title: "Patrocínio executivo",
      description: "Decisões tempestivas sobre recursos.",
      visibility: "PUBLIC",
      sort_order: 10,
    },
    201,
  );
  await apiMutation(
    page,
    "post",
    "/api/v1/governanca/planejamento/riscos/",
    {
      plan_revision: revision.id,
      action: action.id,
      code: "RISCO-001",
      title: "Atraso na contratação",
      description: "O processo pode exceder o prazo.",
      probability: 3,
      impact: 4,
      response: "MITIGATE",
      treatment: "Antecipar estudos técnicos.",
      owner: admin.id,
      due_date: relativeDate(60),
      baseline_status: "OPEN",
      visibility: "PUBLIC",
      sort_order: 10,
    },
    201,
  );

  await resetSession(page);
  await login(page, "bruno.governanca");
  await apiMutation(page, "post", "/api/v1/governanca/planejamento/destinacoes/", {
    plan_revision: revision.id, need: need.id, state: "INCLUDED", reason: "Prioridade do plano",
  }, 201);
  await apiMutation(
    page,
    "post",
    `/api/v1/governanca/planejamento/revisoes-planos/${revision.id}/submeter/`,
    { recorder: admin.id },
  );

  await resetSession(page);
  await login(page, "admin.local");
  await apiMutation(
    page,
    "post",
    `/api/v1/governanca/planejamento/revisoes-planos/${revision.id}/decidir/`,
    {
      outcome: "APPROVED",
      reference: `ATA-MINUTA-${suffix}`,
      decided_on: startDate,
      opinion: "Minuta consolidada aprovada.",
      evidence_url: `https://atas.example.invalid/${suffix}/minuta`,
    },
  );

  await resetSession(page);
  await login(page, "gina.editorial");
  let publication;
  for (let attempt = 0; attempt < 30; attempt += 1) {
    const csrf = await csrfToken(page);
    const response = await page.request.post("/api/v1/publicacoes/prepare/", {
      data: { resource_type: "PLAN", resource_id: plan.id },
      headers: { "X-CSRFToken": csrf },
    });
    if (response.status() === 201) {
      publication = await response.json();
      break;
    }
    await page.waitForTimeout(1000);
  }
  expect(publication).toBeTruthy();
  await apiMutation(
    page,
    "post",
    `/api/v1/publicacoes/${publication.id}/submit/`,
    { reviewer: joao.id },
  );

  await resetSession(page);
  await login(page, "joao.multifuncao");
  await apiMutation(
    page,
    "post",
    `/api/v1/publicacoes/${publication.id}/approve/`,
    {},
  );
  await resetSession(page);
  await expectPublishedPlan(page, plan);
});

test("fiscalização contratual percorre criação, edição, devolução e aprovação independente", async ({
  page,
}) => {
  const suffix = Date.now().toString(36);
  await login(page, "elena.contratos");
  const contracts = await apiList(page, "/api/v1/contratos/");
  const seedContract = contracts.find((item) => item.number === "ACE-001");
  const seedReviews = await apiList(page, "/api/v1/fiscalizacoes-contratuais/");
  const seedReview = seedReviews.find(
    (item) => item.reviewer && item.state === "APPROVED",
  );
  expect(seedContract).toBeTruthy();
  expect(seedReview).toBeTruthy();

  const contract = await apiMutation(
    page,
    "post",
    "/api/v1/contratos/",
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
    `/api/v1/contratos/${contract.id}/`,
    {
      notes: "Contrato criado e editado pelo teste de aceitação.",
    },
  );
  expect(editedContract.notes).toContain("criado e editado");

  const review = await apiMutation(
    page,
    "post",
    "/api/v1/fiscalizacoes-contratuais/",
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
    `/api/v1/fiscalizacoes-contratuais/${review.id}/submit/`,
    { reviewer: seedReview.reviewer },
  );
  expect(submitted.state).toBe("REVIEW");

  const csrf = await csrfToken(page);
  const selfApproval = await page.request.post(
    `/api/v1/fiscalizacoes-contratuais/${review.id}/approve/`,
    { data: {}, headers: { "X-CSRFToken": csrf } },
  );
  expect([400, 403]).toContain(selfApproval.status());

  await resetSession(page);
  await login(page, "joao.multifuncao");
  const returned = await apiMutation(
    page,
    "post",
    `/api/v1/fiscalizacoes-contratuais/${review.id}/return/`,
    { reason: "Anexar a memória de cálculo da fiscalização." },
  );
  expect(returned.state).toBe("RETURNED");

  await resetSession(page);
  await login(page, "elena.contratos");
  await apiMutation(
    page,
    "post",
    `/api/v1/fiscalizacoes-contratuais/${review.id}/submit/`,
    {
      reviewer: seedReview.reviewer,
    },
  );
  await resetSession(page);
  await login(page, "joao.multifuncao");
  const approved = await apiMutation(
    page,
    "post",
    `/api/v1/fiscalizacoes-contratuais/${review.id}/approve/`,
    {},
  );
  expect(approved.state).toBe("APPROVED");
});

test("continuidade e mudança percorrem devolução e decisão com segregação", async ({
  page,
}) => {
  const suffix = Date.now().toString(36);
  await login(page, "diego.arquiteto");
  const plans = await apiList(page, "/api/v1/governanca/continuidade/planos/");
  const seedPlan = plans.find((item) => item.code === "ACE-PCN-02");
  expect(seedPlan).toBeTruthy();
  const plan = await apiMutation(
    page,
    "post",
    "/api/v1/governanca/continuidade/planos/",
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
    `/api/v1/governanca/continuidade/planos/${plan.id}/submit/`,
    {
      reviewer: seedPlan.reviewer,
    },
  );

  await resetSession(page);
  await login(page, "bruno.governanca");
  const returnedPlan = await apiMutation(
    page,
    "post",
    `/api/v1/governanca/continuidade/planos/${plan.id}/return/`,
    { reason: "Detalhar a ordem de recuperação das dependências." },
  );
  expect(returnedPlan.status).toBe("RETURNED");
  await resetSession(page);
  await login(page, "diego.arquiteto");
  await apiMutation(
    page,
    "post",
    `/api/v1/governanca/continuidade/planos/${plan.id}/submit/`,
    {
      reviewer: seedPlan.reviewer,
    },
  );
  await resetSession(page);
  await login(page, "bruno.governanca");
  const approvedPlan = await apiMutation(
    page,
    "post",
    `/api/v1/governanca/continuidade/planos/${plan.id}/approve/`,
    {},
  );
  expect(approvedPlan.status).toBe("APPROVED");

  await resetSession(page);
  await login(page, "diego.arquiteto");
  const changes = await apiList(page, "/api/v1/governanca/mudancas/");
  const seedChange = changes.find(
    (item) => item.external_reference === "CHG-ACE-002",
  );
  expect(seedChange).toBeTruthy();
  const plannedStart = new Date(Date.now() + 10 * 86_400_000);
  const plannedEnd = new Date(plannedStart.getTime() + 3 * 3_600_000);
  const change = await apiMutation(
    page,
    "post",
    "/api/v1/governanca/mudancas/",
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
    `/api/v1/governanca/mudancas/${change.id}/submit/`,
    {
      reviewer: seedChange.decision_reviewer,
    },
  );
  await resetSession(page);
  await login(page, "bruno.governanca");
  const returnedChange = await apiMutation(
    page,
    "post",
    `/api/v1/governanca/mudancas/${change.id}/return/`,
    { reason: "Explicitar a verificação pós-mudança." },
  );
  expect(returnedChange.status).toBe("RETURNED");
  await resetSession(page);
  await login(page, "diego.arquiteto");
  await apiMutation(
    page,
    "post",
    `/api/v1/governanca/mudancas/${change.id}/submit/`,
    {
      reviewer: seedChange.decision_reviewer,
    },
  );
  await resetSession(page);
  await login(page, "bruno.governanca");
  const approvedChange = await apiMutation(
    page,
    "post",
    `/api/v1/governanca/mudancas/${change.id}/approve/`,
    { notes: "Janela, impacto e reversão validados pela governança." },
  );
  expect(approvedChange.status).toBe("APPROVED");
});

test("primeira e segunda linhas concluem campanha SCF com devolução intermediária", async ({
  page,
}) => {
  const suffix = Date.now().toString(36);
  await login(page, "bruno.governanca");
  const seedAssessments = await apiList(
    page,
    "/api/v1/conformidade/avaliacoes/",
  );
  const seedAssessment = seedAssessments.find(
    (item) => item.state === "DEVOLVIDA",
  );
  const campaigns = await apiList(page, "/api/v1/conformidade/campanhas/");
  const seedCampaign = campaigns.find(
    (item) => item.id === seedAssessment?.campaign,
  );
  expect(seedAssessment).toBeTruthy();
  expect(seedCampaign).toBeTruthy();
  const campaign = await apiMutation(
    page,
    "post",
    "/api/v1/conformidade/campanhas/",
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
  const assessments = await apiList(page, "/api/v1/conformidade/avaliacoes/");
  const assessment = assessments.find((item) => item.campaign === campaign.id);
  expect(assessment).toBeTruthy();

  await resetSession(page);
  await login(page, "diego.arquiteto");
  const inProgress = await apiMutation(
    page,
    "patch",
    `/api/v1/conformidade/avaliacoes/${assessment.id}/`,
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
      `/api/v1/conformidade/execucoes-testes/${execution.id}/`,
      {
        result: "FAIL",
        notes: "A amostra do Playwright identificou uma falha controlada.",
      },
    );
  }
  const submitted = await apiMutation(
    page,
    "post",
    `/api/v1/conformidade/avaliacoes/${assessment.id}/submeter/`,
    {},
  );
  expect(submitted.state).toBe("SUBMETIDA");
  const csrf = await csrfToken(page);
  const selfApproval = await page.request.post(
    `/api/v1/conformidade/avaliacoes/${assessment.id}/aprovar/`,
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
    `/api/v1/conformidade/avaliacoes/${assessment.id}/devolver/`,
    { notes: "Complementar a justificativa da amostra." },
  );
  expect(returned.state).toBe("DEVOLVIDA");
  await resetSession(page);
  await login(page, "diego.arquiteto");
  await apiMutation(
    page,
    "post",
    `/api/v1/conformidade/avaliacoes/${assessment.id}/submeter/`,
    {},
  );
  await resetSession(page);
  await login(page, "carla.conformidade");
  const approved = await apiMutation(
    page,
    "post",
    `/api/v1/conformidade/avaliacoes/${assessment.id}/aprovar/`,
    { notes: "Não conformidade confirmada e encaminhada para tratamento." },
  );
  expect(approved.state).toBe("APROVADA");
});

test("segunda linha, fiscalização e auditoria exibem resultados e anexos privados", async ({
  page,
}) => {
  await login(page, "carla.conformidade");
  await page.goto("/gestao/conformidade/avaliacoes/");
  await expect(
    page.getByText("Não conforme", { exact: false }).first(),
  ).toBeVisible();
  await expect(
    page.getByRole("cell", { name: "Devolvida", exact: true }),
  ).toBeVisible();
  await page.goto("/gestao/conformidade/evidencias/");
  await expect(page.getByText("Registro da amostra de controle")).toBeVisible();
  await page.goto("/gestao/conformidade/relatorios-auditoria/");
  await expect(page.getByText("REL-EXT-ACE-01")).toBeVisible();

  await resetSession(page);
  await login(page, "elena.contratos");
  await page.goto("/gestao/contratos/");
  await page.getByRole("link", { name: /ACE-001/ }).click();
  await expect(
    page.getByText("Relatório mensal de disponibilidade"),
  ).toBeVisible();
  await expect(
    page.getByText("Aceitar com glosa", { exact: true }),
  ).toBeVisible();
});
