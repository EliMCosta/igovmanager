const { expect, test } = require("@playwright/test");

const { login, paginatedResults, resetSession } = require("./helpers");

test("projetos e tarefas integram navegação, filtros e caixas de trabalho", async ({
  page,
}) => {
  await login(page, "admin.local");

  let response = await page.goto("/gestao/tarefas/");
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

  response = await page.goto("/gestao/projetos/");
  expect(response.status()).toBe(200);
  await expect(page.getByRole("heading", { name: "Projetos", exact: true })).toBeVisible();
  await expect(page.getByRole("form", { name: "Filtrar projetos" })).toBeVisible();

  response = await page.goto("/gestao/pendencias/");
  expect(response.status()).toBe(404);
});

test("projeto percorre tarefa, impedimento, checklist e encerramento pelo navegador", async ({ page }) => {
  test.setTimeout(120000);
  const suffix = Date.now().toString(36);
  const projectTitle = `Entrega integrada ${suffix}`;
  const taskTitle = `Validar entrega ${suffix}`;
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("dialog", dialog => dialog.accept());
  await login(page, "admin.local");
  const actionsResponse = await page.request.get("/api/v1/governanca/planejamento/acoes/");
  expect(actionsResponse.status()).toBe(200);
  const action = paginatedResults(await actionsResponse.json()).find(item => item.code === "ACE-ACAO-01");
  expect(action).toBeTruthy();
  await page.goto("/gestao/projetos/novo/");
  await page.getByLabel(/Código/).fill(`REV-${suffix}`);
  await page.getByLabel(/Título/).fill(projectTitle);
  await page.getByLabel(/Descrição/).fill("Entrega com aceite verificado.");
  await page.getByLabel(/Gestor/).selectOption({ label: "admin.local" });
  await page.getByLabel("Início planejado").fill(action.planned_start);
  await page.getByLabel("Fim planejado").fill(action.planned_end);
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1 })).toContainText(projectTitle);
  const projectUrl = page.url();
  const projectId = new URL(projectUrl).pathname.split("/").filter(Boolean).at(-1);
  await resetSession(page);
  await login(page, "bruno.governanca");
  const linkResponse = await page.goto(`/gestao/governanca/planejamento/acoes/${action.id}/projetos/`);
  expect(linkResponse.status()).toBe(200);
  await page.locator('select[name="project"]').selectOption(projectId);
  await page.getByRole("button", { name: "Vincular projeto", exact: true }).click();
  await expect(page.getByRole("link", { name: new RegExp(projectTitle) })).toBeVisible();
  await resetSession(page);
  await login(page, "admin.local");
  await page.goto(projectUrl);
  await page.getByRole("button", { name: "Ativar", exact: true }).click();
  await expect(page.locator(".content-heading")).toContainText("Ativo");
  await page.getByRole("link", { name: "Nova tarefa", exact: true }).click();
  await page.getByLabel(/Título/).fill(taskTitle);
  await page.getByLabel(/Responsável/).selectOption({ label: "admin.local" });
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(taskTitle);
  const taskUrl = page.url();
  await page.locator('form[action$="/checklist/adicionar/"] input[name="title"]').fill("Conferir resultado");
  await page.locator('form[action$="/checklist/adicionar/"] button').click();
  await page.locator('form[action$="/complete/"], form[action$="/done/"]').getByRole("button", { name: "Concluir", exact: true }).click();
  await expect(page.getByText("Conclua todos os itens do checklist.", { exact: true })).toBeVisible();
  await page.goto(projectUrl);
  await page.locator('form[action$="/complete/"], form[action$="/done/"]').getByRole("button", { name: "Concluir", exact: true }).click();
  await expect(page.getByText("Encerre todas as tarefas antes de encerrar o projeto.", { exact: true })).toBeVisible();
  await page.goto(taskUrl);
  await page.getByRole("button", { name: "Iniciar/retomar", exact: true }).click();
  const block = page.locator('form[action$="/block/"]');
  await block.locator('[name="justification"]').fill("Aguardando acesso ao ambiente");
  await block.getByRole("button", { name: "Bloquear" }).click();
  await expect(page.locator(".content-heading")).toContainText("Bloqueada");
  await page.getByRole("button", { name: "Iniciar/retomar", exact: true }).click();
  await page.locator('form[action*="/checklist/"][action$="/alternar/"] button').click();
  await page.locator('form[action$="/comentar/"] textarea').fill("Resultado conferido pela equipe.");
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
  await page.goto(projectUrl);
  await page.locator('form[action$="/complete/"], form[action$="/done/"]').getByRole("button", { name: "Concluir", exact: true }).click();
  await expect(page.locator(".content-heading")).toContainText("Concluído");
  expect(errors).toEqual([]);
});
