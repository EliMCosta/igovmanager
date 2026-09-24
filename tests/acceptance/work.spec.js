const { expect, test } = require("@playwright/test");

const { login, paginatedResults, resetSession, reveal } = require("./helpers");

test("projects and tasks integrate navigation, filters, and work queues", async ({
  page,
}) => {
  await login(page, "operator.local");

  let response = await page.goto("/manage/tasks/");
  expect(response.status()).toBe(200);
  await expect(page.getByRole("heading", { name: "Tarefas", exact: true })).toBeVisible();
  const tabs = page.getByRole("navigation", { name: "Caixas de tarefas" });
  for (const name of [
    "Minhas",
    "Filas disponíveis",
    "Acompanhando",
    "Sob minha gestão",
    "Operação",
  ]) {
    await expect(tabs.getByRole("link", { name, exact: true })).toBeVisible();
  }
  await expect(page.getByRole("form", { name: "Filtrar tarefas" })).toBeVisible();
  await tabs.getByRole("link", { name: "Operação", exact: true }).click();
  await expect(tabs.getByRole("link", { name: "Operação", exact: true })).toHaveClass(
    /active/,
  );

  response = await page.goto("/manage/portfolio/projects/");
  expect(response.status()).toBe(200);
  await expect(page.getByRole("heading", { name: "Projetos", exact: true })).toBeVisible();
  await expect(page.getByRole("form", { name: "Filtrar projetos" })).toBeVisible();

  response = await page.goto("/manage/pendencias/");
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
  const transitionForm = status => page.locator('form[action$="/transition/"]').filter({
    has: page.locator(`input[name="target_status"][value="${status}"]`),
  });
  async function openTransitions() {
    const panel = page.getByRole("region", { name: "Alterar situação", exact: true });
    if (!(await panel.isVisible())) {
      await page.getByRole("button", { name: "Mais ações", exact: true }).click();
      await page.getByRole("button", { name: "Alterar situação", exact: true }).click();
    }
    return panel;
  }
  async function transition(status, reason = "") {
    await openTransitions();
    const form = transitionForm(status);
    if (reason) await form.locator('[name="justification"]').fill(reason);
    await form.locator('button[type="submit"]').click();
  }
  await login(page, "operator.local");
  const actionsResponse = await page.request.get("/api/v1/management/planning/actions/");
  expect(actionsResponse.status()).toBe(200);
  const action = paginatedResults(await actionsResponse.json()).find(item => item.code === "ACE-ACAO-01");
  expect(action).toBeTruthy();
  await page.goto("/manage/portfolio/projects/create/");
  await page.getByLabel(/Código/).fill(`REV-${suffix}`);
  await page.getByLabel(/Título/).fill(projectTitle);
  await page.getByLabel(/Descrição/).fill("Entrega com aceite verificado.");
  await (await reveal(page.locator("#id_manager"))).selectOption({ label: "operator.local" });
  await (await reveal(page.locator("#id_unit"))).selectOption({ label: "TIC — Tecnologia da Informação e Comunicação" });
  const service = page.locator('[data-catalog-kind="services"]').filter({ hasText: "Citizen Service Portal" });
  await (await reveal(service)).locator('summary').click();
  await service.locator('[data-item-only]').check();
  await (await reveal(page.locator("#id_planned_start"))).fill(action.planned_start);
  await (await reveal(page.locator("#id_planned_end"))).fill(action.planned_end);
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1 })).toContainText(projectTitle);
  const projectUrl = page.url().split("#")[0];
  const projectId = new URL(projectUrl).pathname.split("/").filter(Boolean).at(-1);
  await resetSession(page);
  await login(page, "bruno.governanca");
  const linkResponse = await page.goto(`/manage/management/planning/actions/${action.id}/projects/`);
  expect(linkResponse.status()).toBe(200);
  await page.locator('select[name="project"]').selectOption(projectId);
  await page.getByRole("button", { name: "Vincular projeto", exact: true }).click();
  await expect(page.getByRole("link", { name: new RegExp(projectTitle) })).toBeVisible();
  await resetSession(page);
  await login(page, "operator.local");
  await page.goto(`${projectUrl}edit/`);
  await page.locator('[data-task-workflow] [name="require_checklist"]').check();
  await page.locator('[data-task-workflow] button[type="submit"]').click();
  await page.locator('form[action$="/activate/"] button').click();
  await page.goto(`${projectUrl}views/work/`);
  await page.goto(await page.locator("[data-task-create]").getAttribute("href"));
  await page.getByLabel(/Título/).fill(taskTitle);
  await (await reveal(page.locator("#id_assignee"))).selectOption({ label: "operator.local" });
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(taskTitle);
  const taskUrl = page.url();
  await page.locator('form[action$="/checklist/add/"] input[name="title"]').fill("Conferir resultado");
  await page.locator('form[action$="/checklist/add/"] button').click();
  await expect(await openTransitions()).toContainText("Conclua todos os itens do checklist.");
  await expect(transitionForm("DONE")).toHaveCount(0);
  await page.goto(`${projectUrl}edit/`);
  await page.locator('form[action$="/complete/"] button').click();
  await expect(page.getByRole("alert")).toContainText("Encerre todas as tarefas");
  await page.goto(taskUrl);
  await transition("IN_PROGRESS");
  await transition("BLOCKED", "Aguardando acesso ao ambiente");
  await expect(page.locator(".content-heading")).toContainText("Bloqueada");
  await transition("IN_PROGRESS");
  await page.locator('form[action*="/checklist/"][action$="/toggle/"] button').click();
  await page.locator('form[action$="/comment/"] textarea').fill("Resultado conferido pela equipe.");
  await page.getByRole("button", { name: "Comentar", exact: true }).click();
  await expect(page.getByText("Resultado conferido pela equipe.", { exact: true })).toBeVisible();
  for (const width of [390, 768, 1440]) {
    await page.setViewportSize({ width, height: 1000 });
    await openTransitions();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await expect(transitionForm("DONE").locator('button[type="submit"]')).toBeVisible();
  }
  await transition("DONE");
  await expect(page.locator(".content-heading")).toContainText("Concluída");
  await expect(page.getByRole("link", { name: "Editar", exact: true })).toHaveCount(0);
  await page.goto(`${projectUrl}edit/`);
  await page.locator('form[action$="/complete/"] button').click();
  await expect(page.locator("header.content-heading")).toContainText("Concluída");
  expect(errors).toEqual([]);
});
