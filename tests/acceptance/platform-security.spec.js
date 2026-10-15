const { expect, test } = require("@playwright/test");

const { csrfToken, endsWith, login } = require("./helpers");

const LOGIN_REDIRECT = /^\/account\/login\/\?next=/;

test("signing out ends the session, and replaying its cookie does not reopen management", async ({
  page, playwright, baseURL,
}) => {
  await login(page, "iris.leitora");
  await expect(page).toHaveURL(/\/manage\//);
  const session = (await page.context().cookies()).find(cookie => cookie.name === "sessionid");
  expect(session).toBeTruthy();
  // Another client holding the cookie is signed in until the person signs out.
  const replay = await playwright.request.newContext({
    baseURL, extraHTTPHeaders: { Cookie: `sessionid=${session.value}` },
  });
  try {
    expect((await replay.get("/manage/help/", { maxRedirects: 0 })).status()).toBe(200);
    await page.getByRole("button", { name: "Account menu", exact: true }).click();
    await page.getByRole("button", { name: "Sign out", exact: true }).click();
    await expect(page.getByText("You have signed out.")).toBeVisible();
    await page.goto("/manage/");
    await expect(page).toHaveURL(/\/account\/login\/\?next=/);

    const response = await replay.get("/manage/help/", { maxRedirects: 0 });
    expect(response.status()).toBe(302);
    expect(response.headers().location).toMatch(LOGIN_REDIRECT);
  } finally {
    await replay.dispose();
  }
});

test("pages, the API and static assets carry the security headers through nginx", async ({ page }) => {
  await login(page, "iris.leitora");
  const html = await page.request.get("/manage/help/");
  expect(html.status()).toBe(200);
  const api = await page.request.get("/api/v1/");
  expect(api.status()).toBe(200);
  for (const [name, response] of [["page", html], ["API", api]]) {
    const headers = response.headers();
    expect(headers["content-security-policy"], name).toContain("frame-ancestors 'none'");
    expect(headers["x-frame-options"], name).toBe("DENY");
    expect(headers["x-content-type-options"], name).toBe("nosniff");
    expect(headers["referrer-policy"], name).toBe("same-origin");
    expect(headers["permissions-policy"], name).toContain("camera=()");
    expect(headers["cross-origin-opener-policy"], name).toBe("same-origin");
  }
  // nginx serves static files itself, so only its own headers reach them.
  const stylesheet = (await html.text()).match(/href="(\/static\/[^"]+\.css)"/)[1];
  const asset = await page.request.get(stylesheet);
  expect(asset.status()).toBe(200);
  expect(asset.headers()["content-type"]).toContain("text/css");
  expect(asset.headers()["x-content-type-options"], stylesheet).toBe("nosniff");
});

test("anonymous requests reach neither management, the API nor a private file", async ({
  page, playwright, baseURL,
}) => {
  // A private file: an export the worker generated; requested only when none is ready (it is rate limited).
  await login(page, "operator.local");
  await page.goto("/manage/operation/exports/");
  const download = page.locator(`main a[href^="/manage/operation/exports/"]${endsWith("href", "/download/")}`).first();
  if (!(await download.count())) {
    const headers = { "X-CSRFToken": await csrfToken(page) };
    await page.request.post("/manage/operation/exports/create/CSV/", { headers, maxRedirects: 0 });
    await expect(async () => {
      await page.reload();
      await expect(download).toBeVisible({ timeout: 1000 });
    }).toPass({ timeout: 60000 });
  }
  const file = await download.getAttribute("href");
  const owned = await page.request.get(file);
  expect(owned.status()).toBe(200);
  expect(owned.headers()["content-disposition"]).toContain("attachment");

  const anonymous = await playwright.request.newContext({ baseURL });
  try {
    for (const url of ["/manage/", file]) {
      const response = await anonymous.get(url, { maxRedirects: 0 });
      expect(response.status(), url).toBe(302);
      expect(response.headers().location, url).toMatch(LOGIN_REDIRECT);
    }
    expect([401, 403]).toContain((await anonymous.get("/api/v1/")).status());
  } finally {
    await anonymous.dispose();
  }
});

test("a signed-in POST without the CSRF token is refused and changes nothing", async ({ page }) => {
  await login(page, "iris.leitora");
  // A forged sign-out would end the session: without the token it is refused and the session lives on.
  const forged = await page.request.post("/account/logout/", { maxRedirects: 0 });
  expect(forged.status()).toBe(403);
  expect(await forged.text()).toContain("CSRF");
  expect((await page.request.get("/manage/help/", { maxRedirects: 0 })).status()).toBe(200);
  const api = await page.request.post("/api/v1/tasks/", { data: {} });
  expect(api.status()).toBe(403);
  expect(await api.text()).toContain("CSRF");
});
