const { expect, test } = require("@playwright/test");

const { login, paginatedResults, resetSession } = require("./helpers");

test("projects and tasks integrate navigation, filters, and work queues", async ({
  page,
}) => {
  await login(page, "operator.local");

  let response = await page.goto("/management/tasks/");
  expect(response.status()).toBe(200);
  await expect(page.getByRole("heading", { name: "Tarefas", exact: true })).toBeVisible();
  const tabs = page.getByRole("navigation", { name: "Caixas de tarefas" });
  for (const name of [
    "Minhas",
    "Filas disponíveis",
    "Acompanhando",
    "Sob gestão",
    "Operação",
  ]) {
    await expect(tabs.getByRole("link", { name, exact: true })).toBeVisible();
  }
  await expect(page.getByRole("form", { name: "Filtrar tarefas" })).toBeVisible();
  await tabs.getByRole("link", { name: "Operação", exact: true }).click();
  await expect(tabs.getByRole("link", { name: "Operação", exact: true })).toHaveClass(
    /active/,
  );

  response = await page.goto("/management/projects/");
  expect(response.status()).toBe(200);
  await expect(page.getByRole("heading", { name: "Projetos", exact: true })).toBeVisible();
  await expect(page.getByRole("form", { name: "Filtrar projetos" })).toBeVisible();

  response = await page.goto("/management/pendencias/");
  expect(response.status()).toBe(404);
});

test("project workflow covers tasks, blockers, checklists, and closure in the browser", async ({ page }) => {
  test.setTimeout(120000);
  page.setDefaultTimeout(10000);
  const suffix = Date.now().toString(36);
  const projectTitle = `Entrega integrada ${suffix}`;
  const taskTitle = `Validar entrega ${suffix}`;
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("dialog", dialog => dialog.accept());
  await login(page, "operator.local");
  const actionsResponse = await page.request.get("/api/v1/governance/planning/actions/");
  expect(actionsResponse.status()).toBe(200);
  const action = paginatedResults(await actionsResponse.json()).find(item => item.code === "ACE-ACAO-01");
  expect(action).toBeTruthy();
  await page.goto("/management/projects/create/");
  await page.getByLabel(/Código/).fill(`REV-${suffix}`);
  await page.getByLabel(/Título/).fill(projectTitle);
  await page.getByLabel(/Descrição/).fill("Entrega com aceite verificado.");
  await page.locator('[name="manager"]').selectOption({ label: "operator.local" });
  await page.locator("#id_unit").selectOption({ label: "TIC — Information and Communication Technology" });
  await page.locator("#id_services").selectOption({ label: "Citizen Service Portal — Diego Arquiteto" });
  await page.locator("#id_planned_start").fill(action.planned_start);
  await page.locator("#id_planned_end").fill(action.planned_end);
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1 })).toContainText(projectTitle);
  const projectUrl = page.url();
  const projectId = new URL(projectUrl).pathname.split("/").filter(Boolean).at(-1);
  await resetSession(page);
  await login(page, "bruno.governanca");
  const linkResponse = await page.goto(`/management/governance/planning/actions/${action.id}/projects/`);
  expect(linkResponse.status()).toBe(200);
  await page.locator('select[name="project"]').selectOption(projectId);
  await page.getByRole("button", { name: "Vincular projeto", exact: true }).click();
  await expect(page.getByRole("link", { name: new RegExp(projectTitle) })).toBeVisible();
  await resetSession(page);
  await login(page, "operator.local");
  await page.goto(`${projectUrl}edit/`);
  await page.locator('form[action$="/activate/"] button').click();
  await page.goto(`${projectUrl}views/work/`);
  await page.goto(await page.locator("[data-task-create]").getAttribute("href"));
  await page.getByLabel(/Título/).fill(taskTitle);
  await page.getByLabel(/Responsável/).selectOption({ label: "operator.local" });
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(taskTitle);
  const taskUrl = page.url();
  await page.locator('form[action$="/checklist/add/"] input[name="title"]').fill("Conferir resultado");
  await page.locator('form[action$="/checklist/add/"] button').click();
  await page.locator('form[action$="/complete/"], form[action$="/done/"]').getByRole("button", { name: "Concluir", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("Conclua todos os itens do checklist.");
  await page.goto(`${projectUrl}edit/`);
  await page.locator('form[action$="/complete/"] button').click();
  await expect(page.getByRole("alert")).toContainText("Encerre todas as tarefas");
  await page.goto(taskUrl);
  await page.getByRole("button", { name: "Iniciar/retomar", exact: true }).click();
  const block = page.locator('form[action$="/block/"]');
  await page.getByRole("button", { name: "Mais ações", exact: true }).click();
  await page.getByRole("button", { name: "Bloquear", exact: true }).click();
  await block.locator('[name="justification"]').fill("Aguardando acesso ao ambiente");
  await block.locator("button").click();
  await expect(page.locator(".content-heading")).toContainText("Bloqueada");
  await page.getByRole("button", { name: "Iniciar/retomar", exact: true }).click();
  await page.locator('form[action*="/checklist/"][action$="/toggle/"] button').click();
  await page.locator('form[action$="/comment/"] textarea').fill("Resultado conferido pela equipe.");
  await page.getByRole("button", { name: "Comentar", exact: true }).click();
  await expect(page.getByText("Resultado conferido pela equipe.", { exact: true })).toBeVisible();
  for (const width of [390, 768, 1440]) {
    await page.setViewportSize({ width, height: 1000 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await expect(page.locator('form[action$="/complete/"], form[action$="/done/"]').getByRole("button", { name: "Concluir", exact: true })).toBeVisible();
  }
  await page.locator('form[action$="/complete/"], form[action$="/done/"]').getByRole("button", { name: "Concluir", exact: true }).click();
  await expect(page.locator(".content-heading")).toContainText("Concluída");
  await expect(page.getByRole("link", { name: "Editar", exact: true })).toHaveCount(0);
  await page.goto(`${projectUrl}edit/`);
  await page.locator('form[action$="/complete/"] button').click();
  await expect(page.locator("header.content-heading")).toContainText("Concluída");
  expect(errors).toEqual([]);
});
