const { expect, test } = require("@playwright/test");

const { login, resetSession, reveal, submitAndWait } = require("./helpers");

const XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";

test("budget manager funds an appropriation and a separate executor commits within its credit", async ({ page }) => {
  const suffix = Date.now().toString(36);
  const code = `PW-APR-${suffix}`;
  const name = `Cloud services ${suffix}`;
  const year = String(new Date().getFullYear());
  const field = id => reveal(page.locator(`#id_${id}`));
  const save = (name = "Save") => submitAndWait(page, page.getByRole("button", { name, exact: true }));
  const figure = label => page.locator(".detail-grid > div")
    .filter({ has: page.getByText(label, { exact: true }) });

  // Budget administration does not grant financial execution.
  await login(page, "bruno.governanca");
  await page.goto("/manage/management/finance/appropriations/");
  await page.getByRole("link", { name: "New appropriation", exact: true }).click();
  await expect(page.locator("#id_fiscal_year")).toHaveValue(year);
  await (await field("unit")).selectOption({ label: "TIC — Information and Communication Technology" });
  await (await field("code")).fill(code);
  await (await field("name")).fill(name);
  await (await field("initial_amount")).fill("100000");
  await save();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(`${code} · ${name}`);
  const detail = page.url();

  await page.getByRole("link", { name: "New budget movement", exact: true }).click();
  await (await field("kind")).selectOption({ label: "Supplement" });
  await (await field("amount")).fill("25000");
  await (await field("reference")).fill(`SUP-${suffix}`);
  await (await field("reason")).fill("Credit supplemented for the cloud migration.");
  await save("Record budget movement");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(`${code} · ${name}`);
  await expect(figure("Authorized")).toContainText("125,000.00");

  // An expense without a contract charges the appropriation directly; the credit caps its commitment.
  await page.goto("/manage/management/finance/entries/");
  await expect(page.getByRole("link", { name: "New expense without a contract", exact: true })).toHaveCount(0);
  expect((await page.request.get("/manage/management/finance/entries/create/")).status()).toBe(403);
  await resetSession(page);
  await login(page, "olivia.financeiro");
  await page.goto("/manage/management/finance/entries/");
  await page.getByRole("link", { name: "New expense without a contract", exact: true }).click();
  await (await field("entry_type")).selectOption({ label: "Commitment" });
  await expect(page.locator('#id_entry_type option[value="PAYMENT"]')).toHaveCount(0);
  await (await field("supplier")).selectOption({ label: "[ACE] Digital Support Ltd." });
  await (await field("description")).fill(`Cloud subscription ${suffix}`);
  const option = page.locator("#id_appropriation option").filter({ hasText: code });
  await expect(option).toContainText("available for commitment");
  await expect(option).toContainText("125,000.00");
  await (await field("appropriation")).selectOption(await option.getAttribute("value"));
  await (await field("reference")).fill(`NE-${suffix}`);
  await (await field("amount")).fill("130000");
  await save("Record commitment");
  await expect(page.locator(".error-summary")).toContainText("exceeds the available credit of the appropriation");
  await expect(page.locator(".error-summary")).toContainText("125,000.00");
  await (await field("amount")).fill("40000");
  await save("Record commitment");
  await expect(page.getByRole("row").filter({ hasText: `NE-${suffix}` })).toContainText("40,000.00");

  await resetSession(page);
  await login(page, "bruno.governanca");
  await page.goto(detail);
  await expect(figure("Authorized")).toContainText("125,000.00");
  await expect(figure("Committed")).toContainText("40,000.00");
  await expect(figure("Available")).toContainText("85,000.00");
  await page.getByText("Credit composition and planning", { exact: true }).click();
  await expect(figure("Initial")).toContainText("100,000.00");
  await expect(figure("Movements")).toContainText("25,000.00");
  await expect(page.getByRole("row").filter({ hasText: `SUP-${suffix}` })).toContainText("Supplement");
  await expect(page.getByRole("row").filter({ hasText: `NE-${suffix}` }))
    .toContainText(`[ACE] Digital Support Ltd. · Cloud subscription ${suffix}`);

  await page.goto(`/manage/management/finance/appropriations/?q=${code}`);
  const row = page.getByRole("row").filter({ hasText: code });
  await expect(row).toContainText("125,000.00");
  await expect(row).toContainText("85,000.00");
  const exported = await page.request.get(
    await page.getByRole("link", { name: "Export XLSX", exact: true }).getAttribute("href"),
  );
  expect(exported.status()).toBe(200);
  expect(exported.headers()["content-type"]).toBe(XLSX);
  expect(exported.headers()["content-disposition"]).toContain(`govtic-appropriations-${year}.xlsx`);
});
