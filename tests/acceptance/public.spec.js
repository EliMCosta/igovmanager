const { expect, test } = require("@playwright/test");

const { login } = require("./helpers");

test("public portal displays linked snapshots", async ({ page }) => {
  await page.goto("/");
  await expect(
    page.getByRole("navigation", { name: "Main navigation" }),
  ).toBeVisible();

  expect(await page.locator('.public-navigation-list').evaluate(
    element => getComputedStyle(element).listStyleType,
  )).toBe('none');
  const introduction = await page.locator('.public-introduction-content').boundingBox();
  const summary = await page.locator('.public-summary').boundingBox();
  expect(summary.x).toBeGreaterThan(introduction.x + introduction.width);

  const pages = [
    ["/services/", "Citizen Service Portal"],
    ["/processes/", "Manage ICT Operations"],
    ["/suppliers/", "[ACE] Public Cloud S.A."],
    ["/contracts/", "ACE-001"],
    ["/guiding-documents/", "Digital Security and Resilience Policy"],
    ["/guiding-documents/", "Institutional Strategic Plan 2026–2029"],
  ];
  for (const [url, content] of pages) {
    const response = await page.goto(url);
    expect(response.status()).toBe(200);
    await expect(
      page.getByText(content, { exact: false }).first(),
    ).toBeVisible();
  }
});

test("public CSV contains only published snapshot data", async ({
  request,
}) => {
  const response = await request.get("/published-contracts.csv");
  expect(response.status()).toBe(200);
  expect(response.headers()["content-type"]).toContain("text/csv");
  expect(await response.text()).toContain("ACE-001");
});

test("Nginx caches public responses and bypasses authenticated cache", async ({
  page,
  request,
}) => {
  const url = `/?acceptance-cache=${Date.now()}`;
  const first = await request.get(url);
  const second = await request.get(url);
  expect(first.status()).toBe(200);
  expect(first.headers()["x-cache-status"]).toBe("MISS");
  expect(second.headers()["x-cache-status"]).toBe("HIT");

  await login(page, "admin.local");
  const authenticated = await page.goto(url);
  expect(authenticated.status()).toBe(200);
  expect(authenticated.headers()["x-cache-status"]).toBe("BYPASS");
});

test("indicators are inaccessible on the public portal", async ({ page, request }) => {
  const response = await page.goto("/", { waitUntil: "domcontentloaded" });
  expect(response.status()).toBe(200);
  await expect(page.getByRole("heading", { name: "ICT governance portal", exact: true })).toBeVisible();
  await expect(page.locator('a[href^="/indicators/"]')).toHaveCount(0);
  for (const url of ["/indicators/", "/indicators/indicador-publicado/"]) {
    expect((await request.get(url)).status()).toBe(404);
  }
});


test("anonymous language changes recover from token request failures", async ({ page }) => {
  await page.goto("/");
  const form = page.locator("form[data-csrf-url]");
  await expect(form.locator('[name="csrfmiddlewaretoken"]')).toHaveCount(0);
  await page.locator("details").filter({ has: form }).locator("summary").click();
  await form.locator('[name="language"]').selectOption("es");
  await page.route("**/account/csrf/", route => route.abort("failed"));
  await form.locator('button[type="submit"]').click();
  await expect(form.getByRole("alert")).toBeVisible();
  await expect(form.locator('[name="language"]')).toHaveValue("es");
  await page.unroute("**/account/csrf/");
  await form.locator('button[type="submit"]').click();
  await expect(page.locator("html")).toHaveAttribute("lang", "es");
  await expect(page).toHaveURL(/\/$/);
});
