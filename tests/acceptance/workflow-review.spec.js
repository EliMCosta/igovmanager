const { test, expect } = require("@playwright/test");
const { submitAndWait, localDate, login, releaseControl, resetSession, apiList, csrfToken, endsWith, reveal } = require("./helpers");

const TIC = "TIC — Information and Communication Technology";

test("risk acceptance requires rationale and validity and records the assessment", async ({ page }) => {
  const suffix = Date.now().toString(36);
  // Only the risk's owner registers its acceptance, and owners are people (not operator.local).
  await login(page, "bruno.governanca");
  await page.goto("/manage/management/risks/create/");
  await page.locator('[name="code"]').fill(`R-${suffix}`);
  await page.locator('[name="title"]').fill(`Risk ${suffix}`);
  await page.locator('[name="description"]').fill("Risk monitored by management.");
  const field = name => reveal(page.locator(`#id_${name}`));
  await page.locator('[name="category"]').selectOption({ label: "ICT service continuity" });
  await (await field("unit")).selectOption({ label: TIC });
  await (await field("owner")).selectOption({ label: "Bruno Governanca (bruno.governanca)" });
  for (const name of ["probability", "impact", "residual_probability", "residual_impact"]) {
    await (await field(name)).selectOption("2");
  }
  await (await field("response")).selectOption("ACCEPT");
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page.locator(".error-summary")).toContainText("Acceptance shall be valid.");
  await expect(page.locator('[name="title"]')).toHaveValue(`Risk ${suffix}`);
  await (await field("rationale")).fill("Temporary acceptance within the approved tolerance.");
  await (await field("accepted_until")).fill(localDate(30));
  await (await field("next_review")).fill(localDate(30));
  await (await field("treatment_plan")).fill("Reassess the exposure in the next cycle.");
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page.getByRole("heading", { level: 1 })).toContainText(`Risk ${suffix}`);
  await expect(page.locator("main")).toContainText("Temporary acceptance within the approved tolerance.");
});

test("topology accepts dependencies and supports correction of cyclic relationships", async ({ page }) => {
  const suffix = Date.now().toString(36);
  await login(page, "diego.arquiteto");
  const names = [`Source ${suffix}`, `Target ${suffix}`];
  for (const name of names) {
    await page.goto("/manage/portfolio/services/create/");
    await page.getByLabel(/^Name/).fill(name);
    await page.getByLabel("Type of service").selectOption("TECHNICAL");
    await page.getByLabel(/^Description/).fill("Dependency reviewed in the browser.");
    await (await reveal(page.locator("#id_unit"))).selectOption({ label: TIC });
    await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
    await expect(page.getByRole("heading", { level: 1 })).toHaveText(name);
  }
  async function relation(source, target) {
    await page.goto("/manage/management/topology/relationships/create/");
    await page.locator('[name="source"]').selectOption({ label: source });
    await page.locator('[name="target"]').selectOption({ label: target });
    await page.locator('[name="relation"]').selectOption("DEPENDS_ON");
    await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  }
  await relation(names[0], names[1]);
  await expect(page).not.toHaveURL(/relationships\/create/);
  await relation(names[1], names[0]);
  await expect(page.locator(".error-summary")).toContainText("cycle");
  await expect(page.locator('[name="source"] option:checked')).toHaveText(names[1]);
  await page.getByRole("link", { name: "Cancel", exact: true }).click();
  await expect(page).not.toHaveURL(/relationships\/create/);
});

test("imports reject invalid files, import CSV, and export through the worker", async ({ page }) => {
  test.setTimeout(120000);
  page.on("dialog", dialog => dialog.accept());
  const suffix = Date.now().toString(36);
  await login(page, "elena.contratos");
  await page.goto("/manage/operation/imports/create/");
  await page.getByLabel("CSV file").setInputFiles({ name: "invalid.xlsx", mimeType: "application/octet-stream", buffer: Buffer.from("invalid") });
  await page.getByRole("button", { name: "Validate CSV" }).click();
  await expect(page.locator("[data-import-file-summary]")).toContainText("Send a file in CSV format.");
  const csv = [
    "number;year;supplier_name;tax_id;tax_country;object;unit;start_date;end_date;value",
    `REV-${suffix};2026;[PW] Review supplier;11222333000181;BR;[PW] Delivery ${suffix};TIC;2026-01-01;2027-12-31;1000`,
  ].join("\n");
  await page.getByLabel("CSV file").setInputFiles({ name: `review-${suffix}.csv`, mimeType: "text/csv", buffer: Buffer.from(csv) });
  await submitAndWait(page, page.getByRole("button", { name: "Validate CSV" }));
  await expect(page.getByRole("button", { name: "Confirm import" })).toBeVisible({ timeout: 60000 });
  await expect(page.getByRole("heading", { name: "Batch lines" })).toBeVisible();
  await expect(page.getByRole("row").filter({ hasText: `REV-${suffix}` })).toBeVisible();
  await submitAndWait(page, page.getByRole("button", { name: "Confirm import" }));
  await expect.poll(async () => {
    await page.reload();
    return page.locator("#import-status-summary .content-heading").innerText();
  }, { timeout: 60000 }).toContain("Completed");
  await page.goto("/manage/portfolio/contracts/");
  await page.getByRole("button", { name: "Export contracts", exact: true }).click();
  await page.getByRole("button", { name: "Export filtered results (CSV)", exact: true }).click();
  // A refused export is never queued: fail on the warning instead of waiting for a file.
  const download = page.getByRole("link", { name: "Download CSV", exact: true });
  const refusal = page.locator(".ui-alert-warning[role=alert]");
  await expect(download.or(refusal)).toBeVisible({ timeout: 60000 });
  expect(await refusal.allInnerTexts(), "export refused").toEqual([]);
  const response = await page.request.get(await download.getAttribute("href"));
  expect(response.status()).toBe(200);
  expect(await response.text()).toContain(`[PW] Delivery ${suffix}`);
});

test("three personas correct, return, and approve compliance assessments", async ({ page }) => {
  test.setTimeout(240000);
  page.on("dialog", dialog => dialog.accept());
  await login(page, "bruno.governanca");
  const seeds = await apiList(page, "/api/v1/management/compliance/assessments/");
  const seed = seeds.find(item => item.risks.length > 0);
  expect(seed).toBeTruthy();
  const campaigns = await apiList(page, "/api/v1/management/compliance/campaigns/");
  const source = campaigns.find(item => item.id === seed.campaign);
  await releaseControl(page, seed.program_control, source.id);
  const today = localDate();
  const due = localDate(30);
  const created = await page.request.post("/api/v1/management/compliance/campaigns/", {
    headers: { "X-CSRFToken": await csrfToken(page) },
    data: { program: source.program, name: `[PW] Review ${Date.now()}`, starts_on: today,
      due_date: due, controls: [seed.program_control], reviewer: seed.reviewer },
  });
  expect(created.status(), await created.text()).toBe(201);
  const campaign = await created.json();
  const assessment = (await apiList(page, "/api/v1/management/compliance/assessments/")).find(item => item.campaign === campaign.id);
  expect(assessment).toBeTruthy();
  await resetSession(page);
  await login(page, "diego.arquiteto");
  const url = `/manage/management/compliance/assessments/${assessment.id}/`;

  async function execute(notes, { resubmitting = false } = {}) {
    await submitAndWait(page, page.getByRole("link", { name: "Perform assessment", exact: true }));
    await page.locator('#id_result').selectOption("NONCONFORMING");
    await page.locator('[name="actual_maturity"][value="1"]').check();
    await page.locator('#id_justification').fill(notes);
    for (const field of await page.locator('select[name$="-result"]').all()) {
      await field.selectOption("FAIL");
    }
    for (const field of await page.locator('textarea[name$="-notes"]').all()) {
      await field.fill("The sample confirms the need for a corrective action.");
    }
    const risk = await page.locator('[name="risks"] option').first().getAttribute("value");
    expect(risk).toBeTruthy();
    await page.locator('[name="risks"]').selectOption(risk);
    const submit = page.getByRole("button", { name: "Save and submit", exact: true });
    if (resubmitting) {
      await submit.press("Enter");
      const confirmation = page.getByRole("dialog", { name: "Review changes before resubmitting" });
      await submitAndWait(page, confirmation.getByRole("button", { name: "Confirm resubmission", exact: true }));
    } else {
      await submitAndWait(page, submit);
    }
    await expect(page.locator(".content-heading")).toContainText("Submitted");
    await expect(page.getByRole("button", { name: "Validate assessment", exact: true })).toHaveCount(0);
  }
  await page.goto(url);
  await execute("The sample shows failures documented by the first line.");
  await resetSession(page);
  await login(page, "carla.conformidade");
  await page.goto(url);
  const returnForm = page.locator(`form${endsWith("action", "/return/")}`);
  await (await reveal(returnForm.getByLabel("Reason for return"))).fill("Clarify the extent of the analyzed sample.");
  await submitAndWait(page, returnForm.getByRole("button", { name: "Return", exact: true }));
  await expect(page.locator(".content-heading")).toContainText("Returned");
  await resetSession(page);
  await login(page, "diego.arquiteto");
  await page.goto(url);
  await execute("The sample contains ten records; two show execution failures.", { resubmitting: true });
  await resetSession(page);
  await login(page, "carla.conformidade");
  await page.goto(url);
  const approveForm = page.locator(`form${endsWith("action", "/approve/")}`);
  await approveForm.locator('[name="notes"]').fill("Conclusion confirmed by the second line.");
  await submitAndWait(page, approveForm.getByRole("button", { name: "Validate assessment", exact: true }));
  await expect(page.locator(".content-heading")).toContainText("Approved");
  await expect(page.getByRole("heading", { name: "Conformity finding", exact: true })).toBeVisible();
});
