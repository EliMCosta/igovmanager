const fs = require("node:fs");
const path = require("node:path");
const OTPAuth = require("otpauth");
const { expect, test } = require("@playwright/test");

const { expectManagementHome, login, reveal } = require("./helpers");

const secretPath = path.resolve(
  process.env.ACCEPTANCE_STATE_DIR || path.join(__dirname, "../../artifacts/tests/acceptance/state"),
  "contingency-totp-secret.txt",
);

function token(secret) {
  return new OTPAuth.TOTP({
    issuer: "iGovManager",
    label: "contingencia",
    algorithm: "SHA1",
    digits: 6,
    period: 30,
    secret: OTPAuth.Secret.fromBase32(secret),
  }).generate();
}

test("a new LDAP login preserves sessions in other browsers", async ({ browser, baseURL }) => {
  const first = await browser.newContext({ locale: "en-US", baseURL });
  const second = await browser.newContext({ locale: "en-US", baseURL });
  try {
    const firstPage = await first.newPage();
    const secondPage = await second.newPage();
    // A reader with no tasks starts at the first overview it can read.
    await login(firstPage, "iris.leitora");
    await expectManagementHome(firstPage, { overview: "governance" });
    await login(secondPage, "iris.leitora");
    await expectManagementHome(secondPage, { overview: "governance" });
    await firstPage.goto("/manage/help/");
    await expect(firstPage.getByRole("heading", { name: "Help Center", exact: true })).toBeVisible();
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
    page.getByRole("heading", { name: "Users", exact: true }),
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
      page.getByRole("heading", { name: "Configure authenticator" }),
    ).toBeVisible();
    activeSecret = (await page.locator("code").innerText()).replace(/\s+/g, "");
    await page.getByLabel("Confirmation code").fill(token(activeSecret));
    await page.getByRole("button", { name: "Confirm and continue" }).click();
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
  ["ana.admin", "/manage/settings/users/", "Users"],
  [
    "bruno.governanca",
    "/manage/management/strategy/ict-objectives/",
    "Strategic IT objectives",
  ],
  [
    "carla.conformidade",
    "/manage/management/compliance/programs/",
    "Programs and baselines",
  ],
  ["diego.arquiteto", "/manage/portfolio/services/", "Services"],
  ["elena.contratos", "/manage/portfolio/contracts/", "Contracts"],
  ["fabio.fiscal", "/manage/portfolio/contracts/performance-reviews/", "Contract execution monitoring"],
  ["gina.editorial", "/manage/operation/publications/prepare/", "Prepare content"],
  ["hugo.auditor", "/manage/operation/audit/", "Audit trail"],
  ["iris.leitora", "/manage/management/compliance/catalog/", "SCF catalog"],
  ["joao.multifuncao", "/manage/tasks/", "Tasks"],
  ["katia.tic", "/manage/portfolio/services/", "Services"],
];

for (const [username, target, heading] of directoryPersonas) {
  test(`LDAP persona ${username} receives roles and opens its module`, async ({
    page,
  }) => {
    await login(page, username);
    // The auditor and the reader work no tasks, so they start at the first overview they can read.
    await expectManagementHome(page, {
      settings: username === "ana.admin",
      overview: ["hugo.auditor", "iris.leitora"].includes(username) ? "governance" : "",
    });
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
  await expect(page.getByRole("link", { name: "New contract" })).toHaveCount(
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
