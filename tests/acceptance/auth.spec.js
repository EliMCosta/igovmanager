const fs = require("node:fs");
const path = require("node:path");
const OTPAuth = require("otpauth");
const { expect, test } = require("@playwright/test");

const { expectManagementHome, login, reveal } = require("./helpers");

const secretPath = path.resolve(
  __dirname, "../../artifacts/tests/acceptance/state/contingency-totp-secret.txt",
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

test("a new LDAP login preserves sessions in other browsers", async ({ browser, baseURL }) => {
  const first = await browser.newContext({ locale: "pt-BR", baseURL });
  const second = await browser.newContext({ locale: "pt-BR", baseURL });
  try {
    const firstPage = await first.newPage();
    const secondPage = await second.newPage();
    await login(firstPage, "iris.leitora");
    await expectManagementHome(firstPage);
    await login(secondPage, "iris.leitora");
    await expectManagementHome(secondPage);
    await firstPage.goto("/manage/help/");
    await expect(firstPage.getByRole("heading", { name: "Central de ajuda", exact: true })).toBeVisible();
  } finally {
    await first.close();
    await second.close();
  }
});

test("local administrator logs in without LDAP and has global administration", async ({
  page,
}) => {
  await login(page, "admin.local");
  await expectManagementHome(page, { settings: true });
  const response = await page.goto("/manage/settings/users/");
  expect(response.status()).toBe(200);
  await expect(
    page.getByRole("heading", { name: "Usuários", exact: true }),
  ).toBeVisible();
  await expect(page.locator("main").getByText("admin.local · admin.local@govtic.local", { exact: true })).toBeVisible();
});

test("emergency account enrolls real TOTP and requires it on subsequent login", async ({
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
  if (page.url().includes("/account/mfa/setup/")) {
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
      "The emergency account already has TOTP, but the Playwright state volume does not contain the key. Reset the acceptance environment volumes.",
    );
  }
  await expectManagementHome(page, { settings: true });
  const usedToken = token(activeSecret);
  await page.context().clearCookies();
  // The credential prevents replay of the enrollment or previous login counter.
  await expect.poll(() => token(activeSecret), { timeout: 35000 }).not.toBe(usedToken);
  await login(page, "contingencia", { totp: token(activeSecret) });
  await expectManagementHome(page, { settings: true });
});

const directoryPersonas = [
  ["ana.admin", "/manage/settings/users/", "Usuários"],
  [
    "bruno.governanca",
    "/manage/management/strategy/ict-objectives/",
    "Objetivos estratégicos de TIC",
  ],
  [
    "carla.conformidade",
    "/manage/management/compliance/programs/",
    "Programas de conformidade",
  ],
  ["diego.arquiteto", "/manage/portfolio/services/", "Serviços"],
  ["elena.contratos", "/manage/portfolio/contracts/", "Contratos"],
  ["fabio.fiscal", "/manage/portfolio/contracts/performance-reviews/", "Revisões contratuais contratuais"],
  ["gina.editorial", "/manage/operation/publications/prepare/", "Preparar conteúdo"],
  ["hugo.auditor", "/manage/operation/audit/", "Trilha de auditoria"],
  ["iris.leitora", "/manage/management/compliance/catalog/", "Catálogo SCF"],
  ["joao.multifuncao", "/manage/tasks/", "Tarefas"],
  ["katia.tic", "/manage/portfolio/services/", "Serviços"],
];

for (const [username, target, heading] of directoryPersonas) {
  test(`LDAP persona ${username} receives roles and opens its module`, async ({
    page,
  }) => {
    await login(page, username);
    await expectManagementHome(page, { settings: username === "ana.admin" });
    const response = await page.goto(target);
    expect(response.status()).toBe(200);
    await expect(
      page.getByRole("heading", { name: heading, exact: true }),
    ).toBeVisible();
    if (username === "joao.multifuncao") {
      expect((await page.request.get("/manage/operation/queue/")).status()).toBe(403);
    }
  });
}

test("TIC and ADM roles restrict mutations to assigned scope", async ({
  page,
}) => {
  await login(page, "katia.tic");
  await page.goto("/manage/portfolio/services/create/");
  const unit = await reveal(page.locator("#id_unit"));
  const unitOptions = unit.locator("option");
  await expect(unitOptions).toHaveCount(2);
  await expect(unitOptions.nth(1)).toContainText("TIC");
  await expect(unit).not.toContainText("ADM");
  await page.context().clearCookies();

  await login(page, "fabio.fiscal");
  await page.goto("/manage/portfolio/contracts/");
  await expect(page.getByRole("link", { name: "Novo contrato" })).toHaveCount(
    0,
  );
  const forbidden = await page.goto("/manage/portfolio/contracts/create/");
  expect(forbidden.status()).toBe(403);
});

test("LDAP identity with incompatible roles is rejected", async ({
  page,
}) => {
  await login(page, "lucia.inconsistente");
  await expect(page).toHaveURL(/\/account\/login\//);
  await expect(page.locator(".ui-alert-danger")).toBeVisible();
});
