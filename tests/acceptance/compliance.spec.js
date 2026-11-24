const { test, expect } = require("@playwright/test");
const { submitAndWait, csrfToken, endsWith, expectManagementHome, expectPage, localDate, login, releaseControl, resetSession, reveal, onePagePdf } = require("./helpers");

const API = "/api/v1/management/compliance/";
const WEB = "/manage/management/compliance/";
const evidence = require("./compliance-evidence.cjs");
const unique = () => `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`;
async function session(page, user) {
  evidence.actor(page, user);
  await resetSession(page);
  await login(page, user);
  await expectManagementHome(page, { overview: user === "hugo.auditor" ? "governance" : "" });
  await evidence.capture(page, "Real login", {kind:"browser",expected:"authenticated",observed:"authenticated"});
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
  const response = await page.request[method](resource.startsWith("/") ? resource : API + resource, {
    timeout: 45000,
    [multipart ? "multipart" : "data"]: data,
    headers: { "X-CSRFToken": await csrfToken(page) },
  });
  await evidence.capture(page, `${method.toUpperCase()} ${resource}`, {
    kind: "API — text response; screenshot of the context page", expected:status,
    observed:response.status(), response:await response.text(),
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
  await releaseControl(page, assessment.program_control, assessment.campaign);
  const campaign = await mutate(page, "post", "campaigns/", {
    program: program.id, name: `Compliance acceptance ${unique()}`, starts_on: localDate(), due_date: localDate(20),
    controls: [assessment.program_control], reviewer: assessment.reviewer,
  }, 201);
  const created = (await list(page, "assessments")).find(item => item.campaign === campaign.id);
  expect(created).toBeTruthy();
  return { program, campaign, assessment: created };
}
async function newEngagement(page) {
  const { program, assessment } = await seed(page);
  const engagement = await mutate(page, "post", "external-audits/", {
    program: program.id, reference: `AUD-${unique()}`, title: "Acceptance audit",
    audit_firm: "Test audit firm", scope: "Controls and evidence", starts_on: localDate(-2),
  }, 201);
  return { program, engagement, owner: assessment.executor };
}
async function submitForm(page, selector, fields, button) {
  const form = page.locator(selector);
  for (const [name, value] of Object.entries(fields)) {
    await form.locator(`[name="${name}"]`).fill(value);
  }
  await submitAndWait(page, form.getByRole("button", { name: button, exact: true }));
}

test.beforeEach(async ({ page }) => {
  page.on("dialog", dialog => dialog.accept());
});

test.afterEach(async ({page}, info) => {
  await evidence.capture(page, info.title, {kind:"browser",expected:info.expectedStatus,observed:info.status});
});

test("program drafts, baselines, and RASCI preserve validation and history", async ({ page }) => {
  test.setTimeout(120000);
  await session(page, "bruno.governanca");
  const suffix = unique();
  await page.goto(WEB + "programs/create/");
  await page.locator('[name="code"]').fill(`PW-${suffix}`);
  await page.locator('[name="name"]').fill(`Program ${suffix}`);
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page.getByRole("heading", { level: 1 })).toContainText(`Program ${suffix}`);
  const programId = page.url().split("/").at(-2);
  const release = (await list(page, "catalog"))[0];
  await page.goto(WEB + `programs/${programId}/revisions/create/`);
  await page.locator('[name="release"]').selectOption(release.id);
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Control list 1");
  const baselineId = page.url().split("/").at(-2);
  await expect(page.getByRole("button", { name: "Enable revision" })).toBeDisabled();
  await page.getByRole('link', {name: 'Add control', exact: true}).click();
  await expect(page.locator('#baseline-direct')).toHaveAttribute('open');
  await page.locator('#baseline-direct > summary').click();
  const matchingControls = await page.request.get(API + `controls/?release=${release.id}`);
  expect(matchingControls.status()).toBe(200);
  const [control] = (await matchingControls.json()).results;
  const direct = await mutate(page, "post", "direct-controls/", { baseline: baselineId, control: control.id, rationale: "Acceptance requirement" }, 201);
  await mutate(page, "post", `baselines/${baselineId}/activate/`, {}, 400);
  await page.reload();
  const defaults = page.locator(`form${endsWith("action", "/defaults/")}`);
  await page.locator('#baseline-defaults > summary').click();
  await defaults.locator('[name="owner"]').selectOption({ label: "Bruno Governanca (bruno.governanca)" });
  await defaults.locator('[name="target_maturity"]').fill("3");
  await submitAndWait(page, defaults.getByRole("button", { name: "Apply to all" }));
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Confirm default RASCI and configuration");
  await submitAndWait(page, page.getByRole("button", { name: "Confirm and apply", exact: true }));
  await expect(page.locator("main")).toContainText("Bruno Governanca");
  const controls = await list(page, "program-controls");
  const item = controls.find(item => item.baseline === baselineId);
  expect(item.rasci.map(item => item.responsibility).sort()).toEqual(["A", "R"]);
  const responsible = item.rasci.find(item => item.responsibility === "R");
  await mutate(page, "delete", `responsibilities/${responsible.id}/`, {}, 400);
  await mutate(page, "delete", `programs/${programId}/`, {}, 409);
  await mutate(page, "delete", `direct-controls/${direct.id}/`, {}, 204);
  await page.reload();
  await expect(page.getByRole("button", { name: "Enable revision" })).toBeDisabled();
  await mutate(page, "post", `programs/${programId}/archive/`, { reason: "" }, 400);
  await mutate(page, "post", `programs/${programId}/archive/`, { reason: "Acceptance review completed" });
  await mutate(page, "post", `programs/${programId}/adopt/`, { release: release.id, semver: "1.0.0" }, 403);
});

test("assessments require tests and valid evidence, freeze submission, and export CSV/PDF", async ({ page }) => {
  test.setTimeout(240000);
  await session(page, "bruno.governanca");
  const { program, campaign, assessment } = await newCampaign(page);
  await session(page, "diego.arquiteto");
  const url = WEB + `assessments/${assessment.id}/`;
  await page.goto(url);
  // Submission waits until the items under Next action are resolved, starting with the overall result.
  await expect(page.getByRole("button", { name: "Submit evaluation", exact: true })).toBeDisabled();
  await expect(page.locator(".workflow-next-action")).toContainText("overall result");
  await page.getByRole("link", { name: "Perform assessment", exact: true }).click();
  await page.locator('#id_result').selectOption("CONFORMS");
  await page.locator('[name="actual_maturity"][value="3"]').check();
  await page.locator('#id_justification').fill("Sample verified in the browser.");
  for (const field of await page.locator('select[name$="-result"]').all()) await field.selectOption("PASS");
  await submitAndWait(page, page.getByRole("button", { name: "Save draft", exact: true }));
  await submitAndWait(page, page.getByRole("button", { name: "Save and submit", exact: true }));
  await expect(page.getByRole("region", { name: "Pending items from the last save" })).toContainText("requires at least one piece of evidence");
  const content = Buffer.from("Acceptance evidence: compliant sample.\n");
  await mutate(page, "post", "evidence/", { assessment: assessment.id, title: "Invalid file", file: { name: "fake.pdf", mimeType: "application/pdf", buffer: content } }, 400, true);
  const evidence = await mutate(page, "post", "evidence/", { assessment: assessment.id, title: "Compliant sample", file: { name: "sample.txt", mimeType: "text/plain", buffer: content } }, 201, true);
  expect(evidence.sha256).toBe(require("node:crypto").createHash("sha256").update(content).digest("hex"));
  const download = await page.request.get(API + `evidence/${evidence.id}/download/`);
  expect(download.status()).toBe(200);
  expect(await download.body()).toEqual(content);
  await page.reload();
  await submitAndWait(page, page.getByRole("button", { name: "Save and submit", exact: true }));
  await expect(page.locator(".content-heading")).toContainText("Submitted");
  await mutate(page, "delete", `evidence/${evidence.id}/`, {}, 400);
  await mutate(page, "patch", `assessments/${assessment.id}/`, { actual_maturity: 0 }, 403);
  await session(page, "carla.conformidade");
  await mutate(page, "post", `assessments/${assessment.id}/return/`, { notes: "" }, 400);
  await page.goto(url);
  await submitForm(page, `form${endsWith("action", "/approve/")}`, { notes: "Evidence and tests confirmed" }, "Validate assessment");
  await expect(page.locator(".content-heading")).toContainText("Approved");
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
  await expect(page.getByRole("button", { name: "Validate assessment", exact: true })).toHaveCount(0);
  await mutate(page, "post", `assessments/${assessment.id}/approve/`, {}, 403);
});

test("cancellation freezes assessments and requires justification", async ({ page }) => {
  await session(page, "bruno.governanca");
  const { campaign, assessment } = await newCampaign(page);
  await mutate(page, "post", `campaigns/${campaign.id}/cancel/`, { reason: "" }, 400);
  await page.goto(WEB + `campaigns/${campaign.id}/`);
  await page.locator("summary").filter({ hasText: "Campaign administration" }).click();
  await page.locator("summary").filter({ hasText: "Cancel campaign" }).click();
  await submitForm(page, `form${endsWith("action", "/cancel/")}`, { reason: "Duplicate campaign for review" }, "Confirm cancellation");
  await expect(page.locator(".content-heading")).toContainText("Cancelled");
  await session(page, "diego.arquiteto");
  await page.goto(WEB + `assessments/${assessment.id}/`);
  await expect(page.getByRole("link", { name: "Perform assessment", exact: true })).toHaveCount(0);
  await mutate(page, "patch", `assessments/${assessment.id}/`, { actual_maturity: 0 }, 400);
  await mutate(page, "post", `assessments/${assessment.id}/submit/`, {}, 400);
  await mutate(page, "post", "evidence/", { assessment: assessment.id, title: "Late", url: "https://example.org/evidence" }, 400, true);
});

test("diligence supports correction, extension, review, delivery, and closure", async ({ page }) => {
  test.setTimeout(240000);
  await session(page, "carla.conformidade");
  const { engagement, owner } = await newEngagement(page);
  const reference = `DIL-${unique()}`;
  await page.goto(WEB + `external-audits/${engagement.id}/diligences/create/`);
  for (const [name, value] of Object.entries({ reference, title: "Requested samples", request_text: "Send control records", received_on: localDate(), response_due_date: localDate(-1) })) {
    await page.locator(`[name="${name}"]`).fill(value);
  }
  await page.locator('[name="owner"]').selectOption(String(owner));
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page.locator(".error-summary")).toContainText("receipt");
  await page.locator('[name="response_due_date"]').fill(localDate(10));
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page.getByRole("heading", { level: 1 })).toContainText(reference);
  const url = page.url();
  const id = url.split("/").at(-2);
  await mutate(page, "post", `diligences/${id}/close/`, { notes: "Before sending" }, 400);
  await session(page, "diego.arquiteto");
  await page.goto(url);
  await page.getByRole("link", { name: "Request extension", exact: true }).click();
  await page.locator('[name="requested_due_date"]').fill(localDate(5));
  await page.locator('[name="justification"]').fill("Additional sample");
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page.locator(".error-summary")).toContainText("after the current deadline");
  await page.locator('[name="requested_due_date"]').fill(localDate(20));
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page).toHaveURL(url);
  const extension = (await list(page, "diligence-extensions")).find(item => item.diligence === id);
  await mutate(page, "post", `diligence-extensions/${extension.id}/approve/`, {}, 400);
  await submitForm(page, `form${endsWith("action", "/responses/submit/")}`, { response_text: "First version of the response" }, "Submit for second-line review");
  await expect(page.locator(".content-heading")).toContainText("In review");
  await session(page, "carla.conformidade");
  await page.goto(url);
  // One form decides the extension: Reject extension is its action and Approve extension overrides it with formaction.
  await submitAndWait(page, page.locator(`form[action*="/diligence-extensions/${extension.id}/"]`).getByRole("button", { name: "Approve extension", exact: true }));
  await submitForm(page, `form[action*="/diligence-responses/"]${endsWith("action", "/return/")}`, { notes: "Detail the sample" }, "Return reply");
  await expect(page.locator(".content-heading")).toContainText("In attendance");
  await session(page, "diego.arquiteto");
  await page.goto(url);
  await submitForm(page, `form${endsWith("action", "/responses/submit/")}`, { response_text: "Final version: ten records examined" }, "Submit for second-line review");
  await session(page, "carla.conformidade");
  await page.goto(url);
  // The review form posts Return reply by default; Approve reply overrides it with formaction.
  await submitAndWait(page, page.locator(`form[action*="/diligence-responses/"]${endsWith("action", "/return/")}`).getByRole("button", { name: "Approve reply", exact: true }));
  await submitForm(page, `form${endsWith("action", "/send/")}`, { delivery_reference: "FILING-ACCEPTANCE" }, "Register external upload");
  await expect(page.locator(".content-heading")).toContainText("Answered");
  await submitForm(page, `form${endsWith("action", "/close/")}`, { notes: "Receipt confirmed by the auditors" }, "Close audit request");
  await expect(page.locator(".content-heading")).toContainText("Closed");
  await mutate(page, "post", "diligence-documents/", { diligence: id, direction: "RESPONSE", title: "Late document", url: "https://example.org/late" }, 400, true);
});

test("external findings preserve records and independent response review", async ({ page }) => {
  test.setTimeout(240000);
  await session(page, "carla.conformidade");
  const { engagement, owner } = await newEngagement(page);
  const suffix = unique();
  await page.goto(WEB + `external-audits/${engagement.id}/reports/create/`);
  for (const [name, value] of Object.entries({ reference: `REL-${suffix}`, title: "Original acceptance report", issued_on: localDate(), received_on: localDate(), response_due_date: localDate(10) })) {
    await page.locator(`[name="${name}"]`).fill(value);
  }
  await page.locator('[name="file"]').setInputFiles({ name: "report.txt", mimeType: "text/plain", buffer: Buffer.from("Original report: fix the controls.") });
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page.getByRole("heading", { level: 1 })).toContainText("Original acceptance report");
  const reportId = page.url().split("/").at(-2);
  await page.goto(WEB + `audit-reports/${reportId}/findings/create/`);
  for (const [name, value] of Object.entries({ reference: `ACH-${suffix}`, title: `Finding ${suffix}`, description: "The control review needs evidence", response_due_date: localDate(10), remediation_due_date: localDate(30) })) {
    await page.locator(`[name="${name}"]`).fill(value);
  }
  await page.locator('[name="severity"]').selectOption("HIGH");
  await page.locator('[name="owner"]').selectOption(String(owner));
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(`Finding ${suffix}`);
  const url = page.url();
  const findingId = url.split("/").at(-2);
  await session(page, "diego.arquiteto");
  await page.goto(url);
  const disposition = page.locator("form[data-disposition-form]");
  await (await reveal(disposition.locator('[name="decision"]'))).selectOption("CORRECT");
  await disposition.locator('[name="rationale"]').fill("Correct the execution and retain independent evidence.");
  await disposition.locator('[name="title"]').fill("Review records");
  await disposition.locator('[name="description"]').fill("Check and document the controls");
  await disposition.locator('[name="owner"]').selectOption(String(owner));
  await disposition.locator('[name="due_date"]').fill(localDate(31));
  const record = disposition.getByRole("button", { name: "Record decision", exact: true });
  await submitAndWait(page, record);
  await expect(page.locator(".error-summary")).toContainText("deadline");
  await disposition.locator('[name="due_date"]').fill(localDate(20));
  await submitAndWait(page, record);
  await expect(page.locator('article[id^="finding-action-"]').getByText("Review records", { exact: true })).toBeVisible();
  await session(page, "carla.conformidade");
  await page.goto(url);
  await page.locator("#finding-link-risks > summary").click();
  const riskForm = page.locator(`form${endsWith("action", "/risks/")}`);
  const riskOption = await riskForm.locator('[name="risks"] option').filter({ hasText: 'ACE-RISK-01' }).getAttribute("value");
  await riskForm.locator('[name="risks"]').selectOption(riskOption);
  await submitAndWait(page, riskForm.getByRole("button", { name: "Save related institutional risks", exact: true }));
  await mutate(page, "post", `external-audits/${engagement.id}/close/`, {}, 400);
  // Adding a shared correction changes the treatment approved for this institutional risk.
  await session(page, "bruno.governanca");
  const referrals = "/api/v1/management/referrals/";
  const referral = await mutate(page, "post", referrals, {
    risk: riskOption, authority: "Synthetic risk committee", reference: `DEC-${suffix}`,
    sent_on: localDate(), expected_on: localDate(),
  }, 201);
  await session(page, "diego.arquiteto");
  const returned = await mutate(page, "post", `${referrals}${referral.id}/return/`, {
    outcome: "APPROVED", decided_on: localDate(), notes: "Fictitious approval of the revised treatment.",
    document: { name: "decision.pdf", mimeType: "application/pdf", buffer: onePagePdf() },
  }, 200, true);
  expect(returned.outcome).toBe("APPROVED");
  await page.goto(url);
  await submitForm(page, `form${endsWith("action", "/move/COMPLETED/")}`, { completion_notes: "Records reviewed" }, "Conclude action");
  await expect(page.locator(".ui-alert-danger")).toContainText("evidence");
  const evidenceForm = page.locator(`form${endsWith("action", "/move/COMPLETED/")}`);
  await (await reveal(evidenceForm.locator('[name="title"]'))).fill("Correction record");
  await evidenceForm.locator('[name="file"]').setInputFiles({ name: "correction.txt", mimeType: "text/plain", buffer: Buffer.from("Correction record") });
  await submitAndWait(page, evidenceForm.getByRole("button", { name: "Add evidence", exact: true }));
  await submitForm(page, `form${endsWith("action", "/move/COMPLETED/")}`, { completion_notes: "Records reviewed and verified" }, "Conclude action");
  await submitForm(page, `form${endsWith("action", "/responses/submit/")}`, { response_text: "The actions were completed; records attached" }, "Submit to second-line review");
  const extension = await mutate(page, "post", "finding-extensions/", { finding: findingId, kind: "RESPONSE", requested_due_date: localDate(15), justification: "Additional time for filing" }, 201);
  await session(page, "carla.conformidade");
  await page.goto(url);
  const approvalForm = `form[action*="/finding-responses/"]${endsWith("action", "/approve/")}`;
  const responseId = new URL(await page.locator(approvalForm).getAttribute("action"), page.url()).pathname.split("/").at(-3);
  await submitForm(page, approvalForm, { notes: "Response validated" }, "Approve reply");
  await expect(page.getByRole("button", { name: "Register upload", exact: true })).toHaveCount(0);
  const blocked = await mutate(page, "post", `finding-responses/${responseId}/send/`, { delivery_reference: "FILING-FINDING" }, 400);
  expect(JSON.stringify(blocked)).toContain("pending extension");
  await mutate(page, "post", `finding-extensions/${extension.id}/approve/`, {});
  await page.reload();
  await submitForm(page, `form[action*="/finding-responses/"]${endsWith("action", "/send/")}`, { delivery_reference: "FILING-FINDING" }, "Register upload");
  await expect(page.locator('form[action*="/findings/"][action*="/move/"]')).toHaveCount(0);
  await mutate(page, "patch", `findings/${findingId}/`, { severity: "LOW" });
  await mutate(page, "post", `external-audits/${engagement.id}/close/`, {});
  await mutate(page, "post", `audit-reports/${reportId}/findings/`, { reference: `LATE-${suffix}`, title: "Late finding", description: "Audit closed" }, 400, true);
});

test("inherited control exceptions require future validity and another manager's decision", async ({ page }) => {
  await session(page, "bruno.governanca");
  const { program: seedProgram } = await seed(page);
  const parent = (await list(page, "programs")).find(item => item.id === seedProgram.parent);
  const parentBaseline = await page.request.get(API + `baselines/${parent.current_baseline}/`);
  const { release } = await parentBaseline.json();
  const program = await mutate(page, "post", "programs/", { code: `EXC-${unique()}`, name: "Acceptance exception", unit: seedProgram.unit, parent: parent.id }, 201);
  const adoption = await mutate(page, "post", `programs/${program.id}/adopt/`, { release, parent_revision: parent.current_baseline, semver: "1.0.0" }, 201);
  const control = (await list(page, "program-controls")).find(item => item.baseline === adoption.baseline.id && item.inherited);
  expect(control).toBeTruthy();
  await page.goto(WEB + `program-controls/${control.id}/exceptions/create/`);
  await page.locator('[name="justification"]').fill("Documented temporary dependency");
  await page.locator('[name="compensating_controls"]').fill("Daily monitoring and manual review");
  await page.locator('[name="valid_until"]').fill(localDate(-1));
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page.locator(".error-summary")).toContainText("future date");
  await page.locator('[name="valid_until"]').fill(localDate(30));
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expectPage(page, WEB + `programs/${program.id}/`);
  const exception = (await list(page, "exceptions")).find(item => item.program_control === control.id);
  expect(exception.status).toBe("REQUESTED");
  await mutate(page, "post", `exceptions/${exception.id}/approve/`, {}, 403);
  await session(page, "operator.local");
  const approved = await mutate(page, "post", `exceptions/${exception.id}/approve/`, { notes: "Compensating controls approved for a limited period" });
  expect(approved.status).toBe("APPROVED");
  await mutate(page, "post", `exceptions/${exception.id}/reject/`, {}, 400);
  await page.goto(WEB + `programs/${program.id}/`);
  await expect(page.locator("main")).toContainText("Approved");
});
