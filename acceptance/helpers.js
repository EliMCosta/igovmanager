const { expect } = require("@playwright/test");

const PASSWORD = process.env.ACCEPTANCE_PASSWORD || "GovTicDemo!2026";

async function login(page, username, { totp = "" } = {}) {
  await page.goto("/conta/entrar/");
  await page.getByLabel(/usuário/i).fill(username);
  await page.getByLabel(/^senha/i).fill(PASSWORD);
  if (totp) {
    await page.getByLabel(/código TOTP/i).fill(totp);
  }
  await page.getByRole("button", { name: "Entrar", exact: true }).click();
}

async function expectManagementHome(page) {
  await expect(page).toHaveURL(/\/gestao\/$/);
  await expect(
    page.getByRole("heading", { name: "Visão geral", exact: true }),
  ).toBeVisible();
}

async function resetSession(page) {
  await page.context().clearCookies();
  await page.goto("/conta/entrar/");
}

async function csrfToken(page) {
  const cookies = await page.context().cookies();
  const csrf = cookies.find((cookie) => cookie.name === "csrftoken");
  if (!csrf) {
    throw new Error("O cookie CSRF não foi emitido para a sessão autenticada.");
  }
  return csrf.value;
}

function paginatedResults(payload) {
  return Array.isArray(payload) ? payload : payload.results || [];
}

module.exports = {
  PASSWORD,
  csrfToken,
  expectManagementHome,
  login,
  paginatedResults,
  resetSession,
};
