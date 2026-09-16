const { expect } = require("@playwright/test");

const PASSWORD = process.env.ACCEPTANCE_PASSWORD || "GovTicDemo!2026";

async function loadTranslations(page) {
  const options = { headers: { "Accept-Language": "pt-BR" } };
  const response = await page.request.get("/jsi18n/", options);
  expect(response.status()).toBe(200);
  const home = await page.request.get("/", options);
  expect(home.status()).toBe(200);
  const locale = (await home.text()).match(/<script id="locale-config"[^>]*>([\s\S]*?)<\/script>/);
  expect(locale).not.toBeNull();
  const config = JSON.stringify(JSON.parse(locale[1]));
  const content = `${await response.text()}\nwindow.govticLocale = Object.freeze(${config});`;
  await page.addInitScript({ content });
  await page.addScriptTag({ content });
}

async function login(page, username, { totp = "" } = {}) {
  await page.goto("/account/login/");
  const usernameField = page.getByLabel(/usuário/i);
  await expect(usernameField).toBeFocused();
  await usernameField.fill(username);
  await page.getByLabel(/^senha/i).fill(PASSWORD);
  if (totp) {
    await page.getByLabel(/código TOTP/i).fill(totp);
  }
  const [response] = await Promise.all([
    page.waitForResponse(response => response.request().method() === "POST" &&
      new URL(response.url()).pathname === "/account/login/"),
    page.getByRole("button", { name: "Entrar", exact: true }).click(),
  ]);
  await response.finished();
}

async function expectManagementHome(page) {
  await expect(page).toHaveURL(/\/manage\/overview\/$/);
  await expect(
    page.getByRole("heading", { name: "Visão geral", exact: true }),
  ).toBeVisible();
}

async function resetSession(page) {
  await page.context().clearCookies();
  await page.goto("/account/login/");
}

async function csrfToken(page) {
  const cookies = await page.context().cookies();
  const csrf = cookies.find((cookie) => cookie.name === "csrftoken");
  if (!csrf) {
    throw new Error("No CSRF cookie was issued for the authenticated session.");
  }
  return csrf.value;
}

async function apiList(page, url) {
  const items = [];
  while (url) {
    const response = await page.request.get(url);
    expect(response.status(), url).toBe(200);
    const payload = await response.json();
    items.push(...paginatedResults(payload));
    url = Array.isArray(payload) ? null : payload.next;
  }
  return items;
}

function paginatedResults(payload) {
  return Array.isArray(payload) ? payload : payload.results || [];
}

module.exports = {
  apiList,
  loadTranslations,
  PASSWORD,
  csrfToken,
  expectManagementHome,
  login,
  paginatedResults,
  resetSession,
};
