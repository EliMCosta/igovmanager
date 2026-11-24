const { expect, test } = require("@playwright/test");

const { submitAndWait, login } = require("./helpers");

// Programs hold only the key: every call below comes from a cookie-less client through nginx.
const bearer = key => ({ Authorization: `Bearer ${key}` });

// The secret appears once, on the page that issues it; "I have stored the key" goes back.
async function copyIssuedKey(page) {
  await expect(page.getByRole("heading", { name: "Copy your key now", exact: true })).toBeVisible();
  const key = await page.getByLabel("Key", { exact: true }).inputValue();
  await page.getByRole("link", { name: "I have stored the key", exact: true }).click();
  return key;
}

test("a service account token reads the API until it is revoked or the account is deactivated", async ({
  page, playwright, baseURL,
}) => {
  const suffix = Date.now().toString(36);
  page.on("dialog", dialog => dialog.accept());
  const client = await playwright.request.newContext({ baseURL });
  const callApi = key => client.get("/api/v1/", { headers: bearer(key) });
  let account = null;
  try {
    await login(page, "admin.local");
    await page.locator("main").getByRole("link", { name: /^API and MCP access/ }).click();
    // The empty list repeats the header action.
    await page.getByRole("link", { name: "New service account", exact: true }).first().click();
    await page.getByLabel(/^Identifier/).fill(`acceptance-${suffix}`);
    await page.getByLabel(/^Name/).fill(`Acceptance reader ${suffix}`);
    await page.getByLabel(/^Purpose/).fill("Reads the REST API during the go-live acceptance run.");
    await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
    await expect(page.getByRole("heading", { level: 1 })).toHaveText(`Acceptance reader ${suffix}`);
    account = page.url();

    async function issue(name) {
      await page.getByLabel(/^Name/).fill(name);
      await submitAndWait(page, page.getByRole("button", { name: "Issue token", exact: true }));
      return copyIssuedKey(page);
    }
    const first = await issue("Inventory sync");
    expect(first).toMatch(/^gtc_sa_[0-9a-f]{12}_/);
    const reading = await callApi(first);
    expect(reading.status(), await reading.text()).toBe(200);
    expect(await reading.json()).toHaveProperty("tasks");

    await submitAndWait(page, page.getByRole("row").filter({ hasText: "Inventory sync" }).getByRole("button", { name: "Revoke" }));
    await expect(page.getByText("Token revoked. It stopped working immediately.")).toBeVisible();
    const revoked = await callApi(first);
    expect(revoked.status()).toBe(401);
    expect(revoked.headers()["www-authenticate"]).toContain("Bearer");

    const second = await issue("Reporting");
    expect((await callApi(second)).status()).toBe(200);
    await submitAndWait(page, page.getByRole("button", { name: "Deactivate", exact: true }));
    await expect(page.getByText("Service account deactivated. Its tokens stop working immediately.")).toBeVisible();
    expect((await callApi(second)).status()).toBe(401);
    account = null;
  } finally {
    // A run stopped early must not leave an active account whose tokens still work.
    if (account) {
      await page.goto(account);
      const deactivate = page.getByRole("button", { name: "Deactivate", exact: true });
      if (await deactivate.count()) await submitAndWait(page, deactivate);
    }
    await client.dispose();
  }
});

test("a person's read-only MCP key works only while MCP access is on and until the person revokes it", async ({
  page, browser, playwright, baseURL,
}) => {
  const suffix = Date.now().toString(36);
  const keyName = `Assistant ${suffix}`;
  const person = await browser.newContext({ baseURL, locale: "en-US" });
  const hugo = await person.newPage();
  const client = await playwright.request.newContext({ baseURL });
  for (const tab of [page, hugo]) tab.on("dialog", dialog => dialog.accept());
  let id = 0;
  const rpc = (key, method) => client.post("/mcp", {
    headers: { ...bearer(key), Accept: "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18" },
    data: { jsonrpc: "2.0", id: ++id, method, params: method === "initialize"
      ? { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "acceptance", version: "1" } } : {} },
  });

  await login(page, "admin.local");
  await page.goto("/manage/settings/api-access/");
  const switchedOn = page.getByText("On: people can create personal keys in My MCP keys.");
  const wasOn = await switchedOn.isVisible();
  async function mcpAccess(on) {
    await page.goto("/manage/settings/api-access/");
    if ((await switchedOn.isVisible()) !== on) {
      await submitAndWait(page, page.getByRole("button", { name: on ? "Turn on" : "Turn off", exact: true }));
    }
    await expect(on ? switchedOn : page.getByText("Off: nobody can create keys and existing keys do not work.")).toBeVisible();
  }
  try {
    await mcpAccess(true);
    await login(hugo, "hugo.auditor");
    await hugo.getByRole("button", { name: "Account menu", exact: true }).click();
    await hugo.getByRole("link", { name: "My MCP keys", exact: true }).click();
    await hugo.getByLabel(/^Name/).fill(keyName);
    await hugo.getByLabel(/^Expires in/).selectOption({ label: "7 days" });
    await expect(hugo.getByLabel("Allow changes")).not.toBeChecked();
    await submitAndWait(hugo, hugo.getByRole("button", { name: "Create key", exact: true }));
    const key = await copyIssuedKey(hugo);
    expect(key).toMatch(/^gtc_mcp_[0-9a-f]{12}_/);

    const initialized = await rpc(key, "initialize");
    expect(initialized.status(), await initialized.text()).toBe(200);
    expect((await initialized.json()).result).toMatchObject({ protocolVersion: "2025-06-18", serverInfo: { name: "igovmanager" } });
    const listed = await rpc(key, "tools/list");
    expect(listed.status()).toBe(200);
    const tools = (await listed.json()).result.tools.map(tool => tool.name);
    expect(tools).toEqual(expect.arrayContaining(["list_collections", "describe_collection", "get"]));
    expect(tools).not.toContain("write");

    // Off, the organization switch refuses even a valid key; on again, the same key works.
    await mcpAccess(false);
    expect((await rpc(key, "initialize")).status()).toBe(403);
    await mcpAccess(true);
    expect((await rpc(key, "tools/list")).status()).toBe(200);

    await hugo.goto("/manage/my-access/mcp-keys/");
    await submitAndWait(hugo, hugo.getByRole("row").filter({ hasText: keyName }).getByRole("button", { name: "Revoke" }));
    await expect(hugo.getByText("Key revoked. Agents using it lose access immediately.")).toBeVisible();
    expect((await rpc(key, "tools/list")).status()).toBe(401);
  } finally {
    // A run stopped early must not leave the key counting toward the person's five active keys.
    await hugo.goto("/manage/my-access/mcp-keys/");
    const leftover = hugo.getByRole("row").filter({ hasText: keyName }).getByRole("button", { name: "Revoke" });
    if (await leftover.count()) await submitAndWait(hugo, leftover);
    await mcpAccess(wasOn);
    await client.dispose();
    await person.close();
  }
});

test("OAuth clients discover this origin's authorization server from the MCP challenge", async ({
  playwright, baseURL,
}) => {
  const origin = new URL(baseURL).origin;
  const client = await playwright.request.newContext({ baseURL });
  try {
    const challenge = await client.post("/mcp", { data: { jsonrpc: "2.0", id: 1, method: "initialize" } });
    expect(challenge.status()).toBe(401);
    expect(challenge.headers()["www-authenticate"])
      .toContain(`resource_metadata="${origin}/.well-known/oauth-protected-resource"`);

    const resource = await client.get("/.well-known/oauth-protected-resource");
    expect(resource.status()).toBe(200);
    expect(await resource.json()).toMatchObject({ resource: `${origin}/mcp`, authorization_servers: [origin] });

    const server = await client.get("/.well-known/oauth-authorization-server");
    expect(server.status()).toBe(200);
    const metadata = await server.json();
    expect(metadata.issuer).toBe(origin);
    for (const endpoint of ["authorization_endpoint", "token_endpoint", "registration_endpoint"]) {
      expect(new URL(metadata[endpoint]).origin, endpoint).toBe(origin);
    }
    expect(metadata.code_challenge_methods_supported).toEqual(["S256"]);

    // The advertised registration endpoint answers through nginx; nothing is stored.
    const registered = await client.post(metadata.registration_endpoint, {
      data: { client_name: "Acceptance client", redirect_uris: ["http://127.0.0.1:33418/callback"] },
    });
    expect(registered.status(), await registered.text()).toBe(201);
    expect((await registered.json()).client_id).toBeTruthy();
  } finally {
    await client.dispose();
  }
});
