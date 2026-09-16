const crypto = require("node:crypto");
const { expect, test } = require("@playwright/test");

const { csrfToken, login, paginatedResults } = require("./helpers");

const GLPI_URL = process.env.ACCEPTANCE_GLPI_URL || "http://glpi";
const MAILPIT_URL = process.env.ACCEPTANCE_MAILPIT_URL || "http://mailpit:8025";
const APP_TOKEN = process.env.GLPI10_E2E_APP_TOKEN || "govtic-e2e-app-token";
const USER_TOKEN = process.env.GLPI10_E2E_USER_TOKEN || "govtic-e2e-user-token";
const WEBHOOK_SECRET =
  process.env.GLPI_WEBHOOK_SECRET || "govtic-acceptance-webhook-secret";

async function glpiContext(playwright) {
  const bootstrap = await playwright.request.newContext({ baseURL: GLPI_URL });
  const sessionResponse = await bootstrap.get("/apirest.php/initSession", {
    headers: {
      "App-Token": APP_TOKEN,
      Authorization: `user_token ${USER_TOKEN}`,
    },
  });
  expect(sessionResponse.status()).toBe(200);
  const { session_token: sessionToken } = await sessionResponse.json();
  await bootstrap.dispose();
  return playwright.request.newContext({
    baseURL: GLPI_URL,
    extraHTTPHeaders: {
      "App-Token": APP_TOKEN,
      "Session-Token": sessionToken,
      "Content-Type": "application/json",
    },
  });
}

test("GLPI 10 contains synchronized assets, supplier, contract, cost, ticket, and change", async ({
  page,
  playwright,
}) => {
  const glpi = await glpiContext(playwright);
  const expected = [
    ["Computer", "[ACE] Application server 01"],
    ["NetworkEquipment", "[ACE] Network load balancer"],
    ["Appliance", "[ACE] Credential vault"],
    ["Software", "[ACE] Protocol Platform"],
    ["Supplier", "[ACE] Public Cloud S.A."],
    ["Ticket", "[ACE] Intermittent portal slowness"],
    ["Change", "[ACE] Application cluster update"],
  ];
  for (const [itemType, name] of expected) {
    const response = await glpi.get(`/apirest.php/${itemType}?range=0-499`);
    expect(response.status(), itemType).toBe(200);
    const items = await response.json();
    expect(
      items.some((item) => item.name === name),
      `${itemType}: ${name}`,
    ).toBeTruthy();
  }
  const contracts = await (
    await glpi.get("/apirest.php/Contract?range=0-499")
  ).json();
  await login(page, "operator.local");
  const localResponse = await page.request.get("/api/v1/portfolio/contracts/");
  expect(localResponse.status()).toBe(200);
  const localContract = paginatedResults(await localResponse.json()).find(item => item.number === "ACE-001");
  expect(localContract).toBeTruthy();
  const contractNumber = `${localContract.number}/${localContract.year}`;
  const contract = contracts.find((item) => item.num === contractNumber);
  expect(contract).toBeTruthy();
  expect(contract.name).toContain("[ACE]");
  for (const relationType of [
    "ContractCost",
    "Contract_Item",
    "Contract_Supplier",
  ]) {
    const response = await glpi.get(`/apirest.php/${relationType}?range=0-499`);
    expect(response.status(), relationType).toBe(200);
    const relations = await response.json();
    expect(
      relations.some(
        (item) => String(item.contracts_id) === String(contract.id),
      ),
      `${relationType}: contrato ${contractNumber}`,
    ).toBeTruthy();
  }
  await glpi.dispose();

  await page.goto("/manage/settings/integrations/");
  await expect(
    page.getByRole("heading", { name: /GLPI 10/ }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "Conflitos pendentes" }),
  ).toBeVisible();
});

test("Ticket and Change webhooks require signatures, deduplicate, and update mappings", async ({
  page,
  playwright,
}) => {
  await login(page, "operator.local");
  const connectionsResponse = await page.request.get(
    "/api/v1/settings/integrations/connections/",
  );
  expect(connectionsResponse.status()).toBe(200);
  const connection = paginatedResults(await connectionsResponse.json()).find(
    (item) => item.version === "10" && item.enabled,
  );
  expect(connection).toBeTruthy();

  const glpi = await glpiContext(playwright);
  for (const itemType of ["Ticket", "Change"]) {
    const items = await (
      await glpi.get(`/apirest.php/${itemType}?range=0-499`)
    ).json();
    const item = items.find((candidate) =>
      String(candidate.name || "").startsWith("[ACE]"),
    );
    expect(item, itemType).toBeTruthy();
    const body = JSON.stringify({ itemtype: itemType, id: item.id });
    const timestamp = Math.floor(Date.now() / 1000).toString();
    const signature = crypto
      .createHmac("sha256", WEBHOOK_SECRET)
      .update(body + timestamp)
      .digest("hex");
    const headers = {
      "Content-Type": "application/json",
      "X-GLPI-Timestamp": timestamp,
      "X-GLPI-Signature": `sha256=${signature}`,
      "X-GLPI-Delivery": `playwright-${itemType.toLowerCase()}-${item.id}`,
    };
    const url = `/api/v1/integrations/glpi/${connection.id}/webhook`;
    const unsigned = await page.request.post(url, {
      data: body,
      headers: {
        "Content-Type": "application/json",
        "X-GLPI-Timestamp": timestamp,
        "X-GLPI-Delivery": `unsigned-${itemType.toLowerCase()}-${item.id}`,
      },
    });
    expect(unsigned.status()).toBe(401);
    const accepted = await page.request.post(url, { data: body, headers });
    expect(accepted.status()).toBe(202);
    const duplicate = await page.request.post(url, { data: body, headers });
    expect(duplicate.status()).toBe(202);
    expect((await duplicate.json()).duplicate).toBeTruthy();
  }
  await glpi.dispose();

  await expect
    .poll(async () => {
      const response = await page.request.get(
        "/api/v1/settings/integrations/mappings/",
      );
      const mappings = paginatedResults(await response.json());
      return new Set(mappings.map((item) => item.entity_type));
    })
    .toEqual(
      new Set([
        "CHANGE",
        "CI",
        "CONTRACT",
        "CONTRACT_CI",
        "SUPPLIER",
        "TICKET",
      ]),
    );
});

test("reconciliation rejects decisions without explicit confirmation", async ({
  page,
}) => {
  await login(page, "operator.local");
  const mappingsResponse = await page.request.get(
    "/api/v1/settings/integrations/mappings/?state=CONFLICT",
  );
  expect(mappingsResponse.status()).toBe(200);
  const mappings = paginatedResults(await mappingsResponse.json());
  const conflict = mappings.find((item) => item.state === "CONFLICT");
  expect(conflict).toBeTruthy();
  const csrf = await csrfToken(page);
  const response = await page.request.post(
    `/api/v1/settings/integrations/mappings/${conflict.id}/reconcile/`,
    {
      data: { choice: "external", confirmed: false },
      headers: { "X-CSRFToken": csrf },
    },
  );
  expect(response.status()).toBe(400);
  expect((await response.json()).error.detail.confirmed).toContain(
    "Confirm the conciliation explicitly.",
  );
});

test("notifications reach Mailpit and jobs remain auditable", async ({
  page,
  playwright,
}) => {
  const mailpit = await playwright.request.newContext({ baseURL: MAILPIT_URL });
  await expect
    .poll(async () => {
      const response = await mailpit.get("/api/v1/messages");
      if (!response.ok()) return 0;
      const payload = await response.json();
      return payload.total || payload.messages?.length || 0;
    }, { timeout: 15_000 })
    .toBeGreaterThan(0);
  await mailpit.dispose();

  await login(page, "operator.local");
  await page.goto("/manage/operation/queue/?q=notification.email&status=");
  await expect(
    page.getByText("notification.email", { exact: false }).first(),
  ).toBeVisible();
  await page.goto("/manage/operation/audit/?q=ACCEPTANCE_SYNTHETIC_DATA_LOADED");
  await expect(
    page.getByRole("cell", { name: "ACCEPTANCE_SYNTHETIC_DATA_LOADED", exact: true }),
  ).toBeVisible();
});
