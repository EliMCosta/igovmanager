const { expect, test } = require("@playwright/test");

const {
  submitAndWait,
  apiList,
  csrfToken,
  endsWith,
  localDate,
  login,
  paginatedResults,
  releaseControl,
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
    // The consolidated plan is institutional and stays listed beside the unit's own cycles.
    ["/manage/management/strategy/", "ACE-PLAN-2026"],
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
  const name = `[PW] Acceptance service ${suffix}`;
  await login(page, "diego.arquiteto");
  await page.goto("/manage/portfolio/services/create/");
  await page.getByLabel("Name").fill(name);
  await page.getByLabel("Type of service").selectOption("TECHNICAL");
  await page
    .getByLabel("Description")
    .fill("Created by the real Playwright flow.");
  await (await reveal(page.locator("#id_unit")))
    .selectOption({ label: "TIC — Information and Communication Technology" });
  await submitAndWait(page, page.getByRole("button", { name: "Save" }));
  await expect(page.getByRole("heading", { name, exact: true })).toBeVisible();
  await page.getByRole("link", { name: "Edit" }).click();
  await page
    .getByLabel("Description")
    .fill("Created and edited by the real Playwright flow.");
  await submitAndWait(page, page.getByRole("button", { name: "Save" }));
  await expect(
    page.getByText("Created and edited by the real Playwright flow."),
  ).toBeVisible();
});

test("publication supports submission, return, and approval with segregation", async ({
  page,
}) => {
  const suffix = Date.now().toString(36);
  const title = `[PW] Acceptance transparency ${suffix}`;
  await login(page, "gina.editorial");
  await page.goto("/manage/operation/pages/create/");
  await page.getByLabel("Title").fill(title);
  await page
    .getByLabel("URL ID")
    .fill(`pw-transparency-${suffix}`);
  await page
    .getByRole("textbox", { name: "Content mandatory", exact: true })
    .fill("Content created to validate the end-to-end editorial flow.");
  await submitAndWait(page, page.getByRole("button", { name: "Save" }));

  const row = page.getByRole("row").filter({ hasText: title });
  await submitAndWait(page, row.getByRole("button", { name: "Prepare publication" }));
  await expect(page).toHaveURL(/\/operation\/publications\/[0-9a-f-]+\//);
  const publicationUrl = page.url();
  const submission = page.locator(".workflow-action").filter({
    has: page.locator(`form${endsWith("action", "/send/")}`),
  });
  const reviewer = submission.locator('select[name="reviewer"]');
  await expect(reviewer).not.toContainText("Gina Editorial");
  await submission.locator("summary").click();
  await reviewer.selectOption({ label: "Joao Multifuncao" });
  await submitAndWait(page, submission.locator("form").getByRole("button"));
  await expect(
    page.getByText("In review", { exact: false }).first(),
  ).toBeVisible();

  await resetSession(page);
  await login(page, "joao.multifuncao");
  await page.goto(publicationUrl);
  await page.getByText("Return", { exact: true }).click();
  await page
    .getByLabel("Reason for return")
    .fill("Complement the transparency wording.");
  await submitAndWait(page, page.getByRole("button", { name: "Confirm return" }));
  await expect(
    page.getByText("Returned", { exact: false }).first(),
  ).toBeVisible();

  await resetSession(page);
  await login(page, "gina.editorial");
  await page.goto(publicationUrl);
  await submission.locator("summary").click();
  await reviewer.selectOption({ label: "Joao Multifuncao" });
  await submitAndWait(page, submission.locator("form").getByRole("button"));

  await resetSession(page);
  await login(page, "joao.multifuncao");
  await page.goto(publicationUrl);
  page.once("dialog", (dialog) => dialog.accept());
  await submitAndWait(page, page.getByRole("button", { name: "Approve and publish" }));
  await expect(
    page.getByText("Published", { exact: false }).first(),
  ).toBeVisible();
});

test("approved planning passes editorial publication in the browser", async ({ page }) => {
  test.setTimeout(120000);
  page.on("dialog", dialog => dialog.accept());
  await login(page, "operator.local");
  const cycles = await apiList(page, "/api/v1/management/planning/cycles/");
  const cycle = cycles.find(item => item.code === "ACE-PLAN-2026");
  const plans = await apiList(page, "/api/v1/management/planning/plans/");
  const plan = plans.find(item => item.cycle === cycle.id);
  expect(plan.current_revision).toBeTruthy();
  const users = await apiList(page, "/api/v1/settings/users/");
  const publisher = users.find(item => item.username === "joao.multifuncao");
  const response = await page.goto(`/manage/management/planning/cycles/${cycle.id}/?tab=versions`);
  expect(response.status()).toBe(200);
  await submitAndWait(page, page.locator(`form[action*="/PLAN/${plan.id}/"] button`));
  await expect(page.getByRole("heading", { name: "Public preview", exact: true })).toBeVisible();
  const submission = page.locator(".workflow-action").filter({
    has: page.locator(`form${endsWith("action", "/send/")}`),
  });
  await submission.locator("summary").click();
  await submission.locator('select[name="reviewer"]').selectOption(String(publisher.id));
  await submitAndWait(page, submission.locator("form").getByRole("button"));
  const reviewUrl = page.url();
  await resetSession(page);
  await login(page, "joao.multifuncao");
  await page.goto(reviewUrl);
  await submitAndWait(page, page.getByRole("button", { name: "Approve and publish", exact: true }));
  await expect(page.locator(".content-heading")).toContainText("Published");
  await expectPublishedPlan(page, plan);
});

test("contract review supports creation, editing, return, and independent approval", async ({
  page,
  browser,
  baseURL,
}) => {
  // The preparer and reviewer each revisit their work queue after the return and resubmission.
  test.setTimeout(240000);
  const suffix = Date.now().toString(36);
  await login(page, "elena.contratos");
  const contracts = await apiList(page, "/api/v1/portfolio/contracts/");
  const seedContract = contracts.find((item) => item.number === "ACE-001");
  const seedReviews = await apiList(page, "/api/v1/portfolio/contracts/performance-reviews/");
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
      object: "Contract created by the Playwright acceptance flow.",
      supplier: seedContract.supplier,
      unit: seedContract.unit,
      status: "NORMAL",
      phase: "EXECUTION",
      procurement_process: `PW-PROCUREMENT-${suffix}`,
      payment_process: `PW-PAYMENT-${suffix}`,
      active: true,
      notes: "Contract draft from the acceptance test.",
    },
    201,
  );
  const editedContract = await apiMutation(
    page,
    "patch",
    `/api/v1/portfolio/contracts/${contract.id}/`,
    {
      notes: "Contract created and edited by the acceptance test.",
    },
  );
  expect(editedContract.notes).toContain("created and edited");

  // The review itself goes through the contract page, each person in their own browser context.
  const detail = `/manage/portfolio/contracts/${contract.id}/`;
  const task = `Monitoring record · PW-${suffix}`;
  const reviewRow = (current) =>
    current.locator("#contract-monitoring tbody tr").filter({ has: current.locator(".imr-period") });
  const sendForReview = async (current) => {
    const row = reviewRow(current);
    await row.locator("summary", { hasText: "Send for review" }).click();
    await row.locator('select[name="reviewer"]').selectOption(String(seedReview.reviewer));
    await submitAndWait(current, row.getByRole("button", { name: "Send for review", exact: true }));
    await expect(reviewRow(current)).toContainText("In review");
  };
  const inbox = async (current) => {
    await current.goto("/manage/tasks/");
    return current.locator("main");
  };

  await page.goto(detail);
  await page.getByRole("link", { name: "New monitoring record", exact: true }).click();
  await page.locator("#id_kind").selectOption("PERIODIC");
  await (await reveal(page.locator("#id_summary"))).fill("Contract inspection created by Playwright.");
  await (await reveal(page.locator("#id_gross_amount"))).fill("1000.00");
  await (await reveal(page.locator("#id_recommendation"))).selectOption("ACCEPT");
  await (await reveal(page.locator("#id_evidence_url"))).fill("https://evidence.example.invalid/playwright-contract");
  await submitAndWait(page, page.getByRole("button", { name: "Save draft", exact: true }));
  await expect(page.getByRole("alert").filter({ hasText: "Monitoring record saved as draft." })).toBeVisible();
  await expect(reviewRow(page)).toContainText("Draft");

  await reviewRow(page).getByRole("link", { name: "Edit", exact: true }).click();
  await (await reveal(page.locator("#id_gross_amount"))).fill("1200.00");
  await submitAndWait(page, page.getByRole("button", { name: "Save draft", exact: true }));
  await expect(reviewRow(page)).toContainText("1,200.00");

  await sendForReview(page);
  // Whoever prepared it is not offered the decision, and the server refuses it anyway.
  await expect(reviewRow(page).getByRole("button", { name: "Approve", exact: true })).toHaveCount(0);
  const review = (await apiList(page, "/api/v1/portfolio/contracts/performance-reviews/")).find(
    (item) => item.contract === contract.id,
  );
  const selfApproval = await page.request.post(
    `/api/v1/portfolio/contracts/performance-reviews/${review.id}/approve/`,
    { data: {}, headers: { "X-CSRFToken": await csrfToken(page) } },
  );
  expect([400, 403]).toContain(selfApproval.status());

  const reviewerContext = await browser.newContext({ locale: "en-US", baseURL });
  try {
    const reviewer = await reviewerContext.newPage();
    reviewer.on("dialog", (dialog) => dialog.accept());
    await login(reviewer, "joao.multifuncao");
    await expect(await inbox(reviewer)).toContainText(task);
    await reviewer.goto(detail);
    const row = reviewRow(reviewer);
    await row.locator("summary", { hasText: "Return" }).click();
    await row.getByLabel("Reason for return").fill("Attach the inspection calculation worksheet.");
    await submitAndWait(reviewer, row.getByRole("button", { name: "Confirm return", exact: true }));
    await expect(reviewRow(reviewer)).toContainText("Returned");
    await expect(await inbox(reviewer)).not.toContainText(task);

    await page.goto(detail);
    await expect(page.locator("#contract-monitoring")).toContainText("Attach the inspection calculation worksheet.");
    await expect(await inbox(page)).toContainText(task);
    await page.goto(detail);
    await reviewRow(page).getByRole("link", { name: "Edit", exact: true }).click();
    await (await reveal(page.locator("#id_evidence_url"))).fill("https://evidence.example.invalid/inspection-calculation");
    await submitAndWait(page, page.getByRole("button", { name: "Save corrections", exact: true }));
    await sendForReview(page);

    await reviewer.goto(detail);
    await submitAndWait(reviewer, reviewRow(reviewer).getByRole("button", { name: "Approve", exact: true }));
    await reveal(reviewRow(reviewer));
    await expect(reviewRow(reviewer)).toContainText("Approved");
    await expect(await inbox(reviewer)).not.toContainText(task);
  } finally {
    await reviewerContext.close();
  }
});

test("continuity supports return and segregated decisions", async ({
  page,
}) => {
  const suffix = Date.now().toString(36);
  await login(page, "diego.arquiteto");
  const plans = await apiList(page, "/api/v1/management/continuity/");
  const seedPlan = plans.find((item) => item.code === "ACE-PCN-02");
  expect(seedPlan).toBeTruthy();
  const plan = await apiMutation(
    page,
    "post",
    "/api/v1/management/continuity/",
    {
      code: `PW-PCN-${suffix}`,
      title: "Continuity plan created by Playwright",
      service: seedPlan.service,
      process: seedPlan.process,
      unit: seedPlan.unit,
      owner: seedPlan.owner,
      strategy: seedPlan.strategy,
      activation_criteria:
        "Outage confirmed during the acceptance test.",
      recovery_procedure:
        "Activate the contingency and validate the dependencies.",
      dependencies: "Identity, network and database.",
      communication_plan:
        "Notify owners and record the timeline.",
      document_url: "https://continuity.example.invalid/playwright",
      next_review: localDate(180),
    },
    201,
  );
  await apiMutation(
    page,
    "post",
    `/api/v1/management/continuity/${plan.id}/submit/`,
    {
      reviewer: seedPlan.reviewer,
    },
  );

  await resetSession(page);
  await login(page, "bruno.governanca");
  const returnedPlan = await apiMutation(
    page,
    "post",
    `/api/v1/management/continuity/${plan.id}/return/`,
    { reason: "Detail the recovery order of the dependencies." },
  );
  expect(returnedPlan.status).toBe("RETURNED");
  await resetSession(page);
  await login(page, "diego.arquiteto");
  await apiMutation(
    page,
    "post",
    `/api/v1/management/continuity/${plan.id}/submit/`,
    {
      reviewer: seedPlan.reviewer,
    },
  );
  await resetSession(page);
  await login(page, "bruno.governanca");
  const approvedPlan = await apiMutation(
    page,
    "post",
    `/api/v1/management/continuity/${plan.id}/approve/`,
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
      title: "Operational change created by Playwright",
      description:
        "Update a component with a documented window and rollback.",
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
    { reason: "Make the post-change verification explicit." },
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
    { notes: "Window, impact and rollback validated by governance." },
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
  await releaseControl(page, seedAssessment.program_control, seedCampaign.id);
  const campaign = await apiMutation(
    page,
    "post",
    "/api/v1/management/compliance/campaigns/",
    {
      program: seedCampaign.program,
      name: `[PW] SCF campaign ${suffix}`,
      starts_on: localDate(0),
      due_date: localDate(30),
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
      result: "NONCONFORMING",
      actual_maturity: 1,
      justification:
        "The acceptance test found incomplete execution of the control.",
    },
  );
  for (const execution of inProgress.tests) {
    await apiMutation(
      page,
      "patch",
      `/api/v1/management/compliance/test-executions/${execution.id}/`,
      {
        result: "FAIL",
        notes: "The Playwright sample identified a controlled failure.",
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
  expect(submitted.state).toBe("SUBMITTED");
  const csrf = await csrfToken(page);
  const selfApproval = await page.request.post(
    `/api/v1/management/compliance/assessments/${assessment.id}/approve/`,
    {
      data: { notes: "Deliberate self-approval attempt." },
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
    { notes: "Complement the sample justification." },
  );
  expect(returned.state).toBe("RETURNED");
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
    { notes: "Nonconformity confirmed and routed for treatment." },
  );
  expect(approved.state).toBe("APPROVED");
});

test("second line, inspectors, and auditors view results and private attachments", async ({
  page,
}) => {
  await login(page, "carla.conformidade");
  await page.goto("/manage/management/compliance/assessments/");
  await page.getByRole("link", { name: /^All assessments and history/ }).click();
  await expect(page).toHaveURL(/assessments=all/);
  await expect(
    page.getByText("Not conforming", { exact: false }).first(),
  ).toBeVisible();
  await expect(
    page.getByRole("cell", { name: "Approved", exact: true }).first(),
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
    page.getByText("Monthly availability report", { exact: true }),
  ).toBeVisible();
  await expect(
    page.getByText("Accept with deduction", { exact: true }),
  ).toBeVisible();
});
