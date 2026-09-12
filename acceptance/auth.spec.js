const fs = require("node:fs");
const path = require("node:path");
const OTPAuth = require("otpauth");
const { expect, test } = require("@playwright/test");

const { expectManagementHome, login } = require("./helpers");

const secretPath = path.resolve(
  ".acceptance-state/contingency-totp-secret.txt",
);

function token(secret) {
  return new OTPAuth.TOTP({
    issuer: "GovTIC",
    label: "contingencia",
    algorithm: "SHA1",
    digits: 6,
    period: 30,
    secret: OTPAuth.Secret.fromBase32(secret),
  }).generate();
}

test("novo login LDAP preserva a sessão já aberta em outro navegador", async ({ browser, baseURL }) => {
  const first = await browser.newContext({ baseURL });
  const second = await browser.newContext({ baseURL });
  try {
    const firstPage = await first.newPage();
    const secondPage = await second.newPage();
    await login(firstPage, "iris.leitora");
    await expectManagementHome(firstPage);
    await login(secondPage, "iris.leitora");
    await expectManagementHome(secondPage);
    await firstPage.goto("/gestao/ajuda/");
    await expect(firstPage.getByRole("heading", { name: "Central de ajuda", exact: true })).toBeVisible();
  } finally {
    await first.close();
    await second.close();
  }
});

test("administrador local entra sem LDAP e possui administração global", async ({
  page,
}) => {
  await login(page, "admin.local");
  await expectManagementHome(page);
  const response = await page.goto("/gestao/configuracoes/usuarios/");
  expect(response.status()).toBe(200);
  await expect(
    page.getByRole("heading", { name: "Usuários", exact: true }),
  ).toBeVisible();
  await expect(page.getByText("admin.local", { exact: false })).toBeVisible();
});

test("contingência faz cadastro TOTP real e exige o código no novo login", async ({
  page,
}) => {
  test.setTimeout(90000);
  const cachedSecret = fs.existsSync(secretPath)
    ? fs.readFileSync(secretPath, "utf8").trim()
    : "";
  await login(page, "contingencia", {
    totp: cachedSecret ? token(cachedSecret) : "",
  });

  let activeSecret = cachedSecret;
  if (page.url().includes("/conta/mfa/configurar/")) {
    await expect(
      page.getByRole("heading", { name: "Configurar autenticador" }),
    ).toBeVisible();
    activeSecret = (await page.locator("code").innerText()).replace(/\s+/g, "");
    await page.getByLabel("Código de confirmação").fill(token(activeSecret));
    await page.getByRole("button", { name: "Confirmar e continuar" }).click();
    fs.mkdirSync(path.dirname(secretPath), { recursive: true });
    fs.writeFileSync(secretPath, `${activeSecret}\n`, { mode: 0o600 });
  }

  if (!activeSecret) {
    throw new Error(
      "A conta de contingência já possui TOTP, mas o volume de estado do Playwright não contém a chave. Redefina os volumes do ambiente de aceite.",
    );
  }
  await expectManagementHome(page);
  const usedToken = token(activeSecret);
  await page.context().clearCookies();
  // The credential prevents replay of the enrollment or previous login counter.
  await expect.poll(() => token(activeSecret), { timeout: 35000 }).not.toBe(usedToken);
  await login(page, "contingencia", { totp: token(activeSecret) });
  await expectManagementHome(page);
});

const directoryPersonas = [
  ["ana.admin", "/gestao/configuracoes/usuarios/", "Usuários"],
  [
    "bruno.governanca",
    "/gestao/governanca/planejamento/objetivos-tic/",
    "Objetivos Estratégicos de TIC (OETICs)",
  ],
  [
    "carla.conformidade",
    "/gestao/conformidade/programas/",
    "Programas de conformidade",
  ],
  ["diego.arquiteto", "/gestao/servicos/", "Serviços"],
  ["elena.contratos", "/gestao/contratos/", "Contratos"],
  ["fabio.fiscal", "/gestao/contratos/fiscalizacoes/", "Fiscalizações contratuais"],
  ["gina.editorial", "/gestao/publicacoes/preparar/", "Preparar conteúdo"],
  ["hugo.auditor", "/gestao/auditoria/", "Trilha de auditoria"],
  ["iris.leitora", "/gestao/conformidade/catalogo/", "Catálogo SCF"],
  ["joao.multifuncao", "/gestao/fila/", "Fila de processamento"],
  ["katia.tic", "/gestao/servicos/", "Serviços"],
];

for (const [username, target, heading] of directoryPersonas) {
  test(`persona LDAP ${username} materializa papéis e abre seu módulo`, async ({
    page,
  }) => {
    await login(page, username);
    await expectManagementHome(page);
    const response = await page.goto(target);
    expect(response.status()).toBe(200);
    await expect(
      page.getByRole("heading", { name: heading, exact: true }),
    ).toBeVisible();
  });
}

test("papéis TIC e ADM limitam as ações mutáveis ao escopo atribuído", async ({
  page,
}) => {
  await login(page, "katia.tic");
  await page.goto("/gestao/servicos/novo/");
  const unitOptions = page.getByRole("combobox", { name: /^Unidade obrigatório$/ }).locator("option");
  await expect(unitOptions).toHaveCount(2);
  await expect(unitOptions.nth(1)).toContainText("TIC");
  await expect(page.getByRole("combobox", { name: /^Unidade obrigatório$/ })).not.toContainText("ADM");
  await page.context().clearCookies();

  await login(page, "fabio.fiscal");
  await page.goto("/gestao/contratos/");
  await expect(page.getByRole("link", { name: "Novo contrato" })).toHaveCount(
    0,
  );
  const forbidden = await page.goto("/gestao/contratos/novo/");
  expect(forbidden.status()).toBe(403);
});

test("identidade LDAP com papéis incompatíveis é recusada", async ({
  page,
}) => {
  await login(page, "lucia.inconsistente");
  await expect(page).toHaveURL(/\/conta\/entrar\//);
  await expect(page.locator(".ui-alert-danger")).toBeVisible();
});
