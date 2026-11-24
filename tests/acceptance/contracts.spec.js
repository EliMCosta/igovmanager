const { expect, test } = require("@playwright/test");

const { hrefTo, localDate, login, resetSession, reveal, submitAndWait } = require("./helpers");

test("contract manager records, follows up and closes a contract; the unit's inspector reads it without editing", async ({ page }) => {
  test.setTimeout(180000);
  const suffix = Date.now().toString(36);
  const year = new Date().getFullYear();
  const object = `Network maintenance ${suffix}`;
  const obligation = `Monthly availability report ${suffix}`;
  const field = id => reveal(page.locator(`#id_${id}`));
  const save = () => submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  const metric = label => page.locator(".detail-grid > div").filter({ has: page.getByRole("term").filter({ hasText: new RegExp(`^${label}$`) }) });
  const nextAction = page.locator(".workflow-next-action");

  await login(page, "elena.contratos");
  await page.goto("/manage/portfolio/contracts/");
  await page.getByRole("link", { name: "New contract", exact: true }).click();
  await (await field("number")).fill(`PW-${suffix}`);
  await (await field("year")).fill(String(year));
  await (await field("unit")).selectOption({ label: "ADM — Administration and Contracts" });
  await (await field("supplier")).selectOption({ label: "[ACE] Digital Support Ltd." });
  await (await field("object")).fill(object);
  await (await field("procurement_process")).fill(`PROC-${suffix}`);
  await save();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(object);
  const detail = new URL(page.url()).pathname;
  const edit = `${detail}edit/`;
  // The value and term come from the original instrument; the manager from the people responsible.
  const setup = page.getByRole("region", { name: "Complete the contract record", exact: true });
  await expect(setup).toBeVisible();
  await expect(setup).toContainText("Add the original instrument: duration, amount");
  await expect(setup).toContainText("Designate the people responsible: manager");

  await setup.getByRole("link", { name: /Add the original instrument/ }).click();
  await expect(page.locator("#id_instrument_type")).toHaveValue("ORIGINAL");
  await (await field("identifier")).fill(`CT-${suffix}`);
  await (await field("start_date")).fill(`${year}-01-01`);
  await (await field("end_date")).fill(`${year + 1}-12-31`);
  await (await field("value")).fill("480000");
  await (await field("signed_at")).fill(`${year}-01-01`);
  await save();

  await setup.getByRole("link", { name: /Designate the people responsible/ }).click();
  await (await field("role")).selectOption({ label: "Manager" });
  await (await field("user")).selectOption({ label: "Elena Contratos (elena.contratos)" });
  await save();

  await expect(page.getByRole("link", { name: "Add financial entry", exact: true, includeHidden: true })).toHaveCount(0);
  const createFinancial = `${detail}financial-entries/create/`;
  expect((await page.request.get(createFinancial)).status()).toBe(403);
  await resetSession(page);
  await login(page, "renata.financeiro.tic");
  expect((await page.request.get(createFinancial)).status()).toBe(403);
  await resetSession(page);
  await login(page, "olivia.financeiro");
  await page.goto(detail);
  await (await reveal(page.getByRole("link", { name: "Add financial entry", exact: true, includeHidden: true }))).click();
  await (await field("entry_type")).selectOption({ label: "Commitment" });
  await (await field("reference")).fill(`NE-${suffix}`);
  await (await field("amount")).fill("120000");
  await (await field("occurred_on")).fill(localDate());
  await (await field("budget_exception_reason")).fill("Acceptance scenario: authorized unbudgeted commitment TEST-FIN-1.");
  await expect(page.locator('#id_entry_type option[value="PAYMENT"]')).toHaveCount(0);
  await save();

  await resetSession(page);
  await login(page, "elena.contratos");
  await page.goto(detail);
  await (await reveal(page.getByRole("link", { name: "Add obligation", exact: true, includeHidden: true }))).click();
  await (await field("title")).fill(obligation);
  await (await field("description")).fill("Deliver the availability report by the fifth business day.");
  // The owner updates the obligation, so readers and auditors are not offered.
  const owner = await field("owner");
  for (const onlyReads of ["Iris Leitora (iris.leitora)", "Hugo Auditor (hugo.auditor)"]) {
    await expect(owner.locator("option", { hasText: onlyReads }), `owner picker offers ${onlyReads}`).toHaveCount(0);
  }
  await owner.selectOption({ label: "Fabio Fiscal (fabio.fiscal)" });
  await (await field("due_date")).fill(`${year + 1}-01-05`);
  await save();

  await page.locator(`[aria-label="Edit"]${hrefTo(edit)}`).click();
  await (await field("payment_process")).fill(`PAY-${suffix}`);
  await save();

  await expect(page).toHaveURL(url => url.pathname === detail);
  await expect(setup).toHaveCount(0);
  await expect(metric("Current value")).toContainText("480,000.00");
  await expect(metric("Uncommitted balance")).toContainText("360,000.00");
  await expect(metric("Committed")).toContainText("120,000.00");
  await expect(metric("Validity")).toContainText(`12/31/${year + 1}`);
  const original = page.getByRole("row").filter({ hasText: "Original contract" });
  await expect(original).toContainText(`01/01/${year} to 12/31/${year + 1}`);
  await expect(original).toContainText("480,000.00");
  await expect(page.getByRole("row").filter({ hasText: `NE-${suffix}` })).toContainText("Commitment");
  await expect(page.getByRole("row").filter({ hasText: obligation })).toContainText("Pending");
  await expect(page.locator(".person-row").filter({ hasText: "Elena Contratos" })).toContainText("Manager");
  await expect(page.locator("main")).toContainText(`PAY-${suffix}`);

  // The unit's inspector opens it and updates the obligation he owns; the contract record stays with managers.
  await resetSession(page);
  await login(page, "fabio.fiscal");
  expect((await page.goto(detail)).status()).toBe(200);
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(object);
  await expect(metric("Current value")).toContainText("480,000.00");
  await expect(page.getByRole("row").filter({ hasText: obligation })
    .getByRole("link", { name: "Update compliance", exact: true })).toBeVisible();
  await expect(page.locator(hrefTo(edit))).toHaveCount(0);
  for (const url of ["/manage/portfolio/contracts/create/", edit]) {
    expect((await page.goto(url)).status(), url).toBe(403);
  }

  await resetSession(page);
  await login(page, "elena.contratos");
  await page.goto(detail);
  await page.getByRole("button", { name: "Close contract", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Close contract" });
  await expect(dialog).toContainText("There is 1 pending obligation.");
  await expect(dialog.locator('a[href$="#contract-financial"]')).toContainText("120,000.00");
  await dialog.getByLabel("Reason").fill("Scope delivered; the service moves to a new contract.");
  await dialog.getByLabel("Achievement of objectives").fill("Availability targets met all year.");
  await dialog.getByLabel("Lessons learned").fill("Plan the transition three months ahead.");
  await submitAndWait(page, dialog.getByRole("button", { name: "Confirm contract closure", exact: true }));
  await expect(nextAction).toContainText("Contract closed");
  await expect(page.locator(".page-header .ui-badge").first()).toHaveText("Closed");
  await expect(page.locator("main")).toContainText("Availability targets met all year.");
  await expect(page.locator(hrefTo(edit))).toHaveCount(0);
});
