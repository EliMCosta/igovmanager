const { expect, test } = require("@playwright/test");
const { apiList, csrfToken, hrefTo, login, reveal, submitAndWait } = require("./helpers");

const CONTRACTS = "/manage/portfolio/contracts/";

// One read rule decides the list page, its API and the menu entry (the 403 page draws the menu too).
async function expectContracts(page, allowed) {
  const response = await page.goto(CONTRACTS);
  expect(response.status()).toBe(allowed ? 200 : 403);
  await expect(page.locator(`#managementSidebar a${hrefTo(CONTRACTS)}`)).toHaveCount(allowed ? 1 : 0);
  expect((await page.request.get("/api/v1/portfolio/contracts/")).status()).toBe(allowed ? 200 : 403);
}

test("administrator grants and removes module access with a custom role", async ({ page, browser, baseURL }) => {
  const suffix = Date.now().toString(36);
  const code = `PW_CONTRACTS_${suffix.toUpperCase()}`;
  const name = `[PW] Contract reader ${suffix}`;
  const ginaContext = await browser.newContext({ locale: "en-US", baseURL });
  const gina = await ginaContext.newPage();
  await login(gina, "gina.editorial");
  await expectContracts(gina, false);

  page.on("dialog", dialog => dialog.accept());
  await login(page, "admin.local");
  try {
    await page.goto("/manage/settings/");
    await page.getByRole("link", { name: "Roles and permissions" }).click();
    await page.getByRole("link", { name: "New role" }).click();
    await page.getByLabel("Code").fill(code);
    await page.getByLabel("Name").fill(name);
    const permission = async label => reveal(page.getByLabel(label, { exact: true }));
    // A write permission without its read permission is refused.
    await (await permission("Contracts — Update")).check();
    await submitAndWait(page, page.getByRole("button", { name: "Save" }));
    await expect(page.locator("[data-error-summary]")).toContainText("Writing permissions require explicit reading");
    await (await permission("Contracts — Update")).uncheck();
    await (await permission("Contracts — Read")).check();
    await submitAndWait(page, page.getByRole("button", { name: "Save" }));
    await expect(page.getByRole("heading", { name, exact: true })).toBeVisible();
    const rolePage = page.url();

    await page.goto("/manage/settings/users/?q=gina.editorial");
    await page.getByRole("link", { name: "Gina Editorial" }).click();
    const userPage = page.url();
    await page.getByRole("link", { name: "Add assignment" }).click();
    await page.getByRole("combobox", { name: "Role" }).selectOption({ label: name });
    await page.getByRole("combobox", { name: /Assignment scope/ }).selectOption("GLOBAL");
    await submitAndWait(page, page.getByRole("button", { name: "Save" }));
    const assignment = page.getByRole("row").filter({ hasText: name });
    await expect(assignment).toContainText("Global");
    await expect(assignment).toContainText("Local");

    // Her next login re-synchronizes the directory roles and keeps the local grant.
    await ginaContext.clearCookies();
    await login(gina, "gina.editorial");
    await expectContracts(gina, true);

    // Disabling the role interrupts the grant on her open session; the assignment stays as history.
    await page.goto(rolePage);
    await submitAndWait(page, page.getByRole("button", { name: "Disable role" }));
    await expect(page.getByRole("button", { name: "Disable role" })).toHaveCount(0);
    await expectContracts(gina, false);
    await page.goto(userPage);
    await expect(assignment).toContainText("Inactive");
    await submitAndWait(page, assignment.getByRole("button", { name: "Remove" }));
    await expect(assignment).toHaveCount(0);
  } finally {
    // An interrupted run leaves no assignment of the role and the role disabled; a lost session
    // (no CSRF cookie) skips that rather than hiding the original failure.
    const token = await csrfToken(page).catch(() => null);
    try {
      if (token) {
        const headers = { "X-CSRFToken": token };
        for (const item of await apiList(page, "/api/v1/settings/assignments/")) {
          if (item.role === code) await page.request.delete(`/api/v1/settings/assignments/${item.id}/`, { headers });
        }
        await page.request.patch(`/api/v1/settings/roles/${code}/`, { data: { active: false }, headers });
      }
    } finally {
      await ginaContext.close();
    }
  }
});
