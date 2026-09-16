const fs = require("node:fs");
const { test, expect } = require("@playwright/test");
const { loadTranslations } = require("./helpers");

test.beforeEach(async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await loadTranslations(page);
});

// An isolated project database/session is created by project-workspace.seed.py.
test("hybrid project covers Gantt, dependencies, Kanban, and evidence-backed check-ins", async ({ page }) => {
  test.skip(!process.env.PROJECT_WORKSPACE_FIXTURE, "Requires a project fixture in an isolated database");
  test.setTimeout(120000);
  const fixture = JSON.parse(fs.readFileSync(process.env.PROJECT_WORKSPACE_FIXTURE, "utf8"));
  const baseURL = process.env.ACCEPTANCE_BASE_URL || "http://127.0.0.1:8766";
  await page.context().addCookies([{ name: "sessionid", value: fixture.session, url: baseURL }]);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  const projectURL = `/manage/portfolio/projects/${fixture.project}`;
  await page.goto(`${projectURL}/views/gantt/`);
  await expect(page.locator("#project-gantt svg.gantt")).toBeVisible();
  await page.getByRole("button", { name: "Localizar no cronograma: Prepare integration", exact: true }).click();
  await expect(page.locator("[data-gantt-selection]")).toContainText("Prepare integration");
  await expect(page.locator("[data-gantt-selection]")).toContainText("Prioridade normal");
  await expect(page.getByRole("heading", { name: "Dependências" })).toBeVisible();
  await page.locator("[data-gantt-scale]").selectOption("Month");
  await expect(page.locator("#project-gantt svg.gantt")).toBeVisible();
  await expect(page.locator("[data-gantt-selection]")).toContainText("Prepare integration");
  await page.locator("[data-gantt-scale]").selectOption("Day");
  await page.getByRole("button", { name: "Hoje", exact: true }).click();
  await page.getByRole("button", { name: "Início", exact: true }).click();
  await page.goto(`${projectURL}/views/kanban/`);
  await page.getByLabel("Pesquisar", { exact: true }).fill("Validate integration");
  await page.getByRole("button", { name: "Filtrar", exact: true }).click();
  await expect(page.locator("[data-task]")).toHaveCount(1);
  await page.getByRole("link", { name: "Escopo e tarefas", exact: true }).click();
  await expect(page.getByLabel("Pesquisar", { exact: true })).toHaveValue("Validate integration");
  await expect(page.getByRole("link", { name: "Prepare integration", exact: true })).toHaveCount(0);
  await page.goto(`${projectURL}/views/kanban/`);
  const blocked = page.locator(`[data-task="${fixture.b}"]`);
  await expect(blocked.locator("[data-dependency-trigger]")).toBeVisible();
  await blocked.locator("summary").click();
  await expect(blocked.locator('select[name=target_status] option[value=IN_PROGRESS]')).toBeDisabled();
  await expect(blocked.locator('select[name=target_status] option[value=IN_PROGRESS]')).toContainText("Dependência pendente");
  const independent = page.locator(`[data-task="${fixture.c}"]`);
  await page.getByLabel("Cartões compactos").check();
  await expect(page.locator("[data-project-board]")).toHaveClass(/is-compact/);
  await page.getByLabel("Cartões compactos").uncheck();
  await independent.locator("summary").focus();
  await page.keyboard.press("Enter");
  await independent.locator("select[name=target_status]").selectOption("IN_PROGRESS");
  await independent.locator("[data-action-submit]").focus();
  await Promise.all([page.waitForEvent("load"), page.keyboard.press("Enter")]);
  await expect(page.locator(`[data-status=IN_PROGRESS] [data-task="${fixture.c}"]`)).toBeVisible();
  await page.waitForLoadState("load");
  const handle = page.locator(`[data-task="${fixture.c}"] [data-card-handle]`);
  await handle.dragTo(page.locator("[data-status=BLOCKED] .project-column-cards"), { targetPosition: { x: 24, y: 24 } });
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).not.toBeVisible();
  await expect(page.locator(`[data-status=IN_PROGRESS] [data-task="${fixture.c}"]`)).toBeVisible();
  await handle.dragTo(page.locator("[data-status=WAITING] .project-column-cards"), { targetPosition: { x: 24, y: 24 } });
  await page.getByLabel("Motivo da movimentação").fill("Impedimento identificado na homologação");
  await Promise.all([
    page.waitForEvent("load"),
    page.getByRole("button", { name: "Confirmar movimentação" }).click(),
  ]);
  await expect(page.locator(`[data-status=WAITING] [data-task="${fixture.c}"]`)).toBeVisible();
  await page.goto(`${projectURL}/schedule/`);
  await page.getByLabel(/^Tarefa\b/).selectOption(fixture.a);
  const start = new Date(`${fixture.start}T12:00:00Z`);
  start.setUTCDate(start.getUTCDate() + 2);
  const end = new Date(start); end.setUTCDate(end.getUTCDate() + 1);
  await page.getByLabel(/^Novo início(?! do projeto)/).fill(start.toISOString().slice(0, 10));
  await page.getByLabel(/^Novo término(?! do projeto)/).fill(end.toISOString().slice(0, 10));
  await page.getByRole("button", { name: "Simular", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Impacto proposto" })).toBeVisible();
  await expect(page.getByRole("cell", { name: "Validate integration", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Aplicar cronograma" }).click();
  await expect(page.locator("#project-gantt svg.gantt")).toBeVisible();
  await page.goto(`${projectURL}/records/check-ins/create/`);
  await page.getByLabel("Resultado-chave").selectOption(fixture.kr);
  await page.getByLabel("Valor observado").fill("25");
  await page.locator("#id_comment").fill("Pesquisa de satisfação consolidada");
  await page.getByLabel("Referência da evidência").fill("Pesquisa de atendimento — setembro");
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page.getByText("Registro salvo.")).toBeVisible();
  await page.goto(`${projectURL}/views/okrs/`);
  await expect(page.getByText(/Alcance: 25/)).toBeVisible();
  expect(errors).toEqual([]);
});

test("accessible scheduling, milestones, synchronized scrolling, and small screens", async ({ page }) => {
  test.setTimeout(120000);
  test.skip(!process.env.PROJECT_WORKSPACE_FIXTURE, "Requires a project fixture in an isolated database");
  const fixture = JSON.parse(fs.readFileSync(process.env.PROJECT_WORKSPACE_FIXTURE, "utf8"));
  const baseURL = process.env.ACCEPTANCE_BASE_URL || "http://127.0.0.1:8766";
  await page.context().addCookies([{ name: "sessionid", value: fixture.session, url: baseURL }]);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  const projectURL = `/manage/portfolio/projects/${fixture.project}/views`;
  await page.goto(`${projectURL}/gantt/`);
  const chart = page.locator("#project-gantt .gantt-container");
  const list = page.locator("[data-gantt-list]");
  const bar = page.locator(`#project-gantt .bar-wrapper[data-id="${fixture.milestone}"]`);
  for (const scale of ["Day", "Week", "Month", "Week"]) {
    if (scale === "Month") await chart.evaluate(element => { element.scrollLeft = element.scrollWidth; });
    await page.locator("[data-gantt-scale]").selectOption(scale);
    await expect(bar).toHaveClass(/project-milestone/);
    await expect(bar.locator(".bar")).toHaveAttribute("width", "14");
    await bar.focus();
    await page.keyboard.press("Enter");
    await expect(page.locator("[data-gantt-selection]")).toContainText("Portal publication");
    await expect(bar).toHaveAttribute("aria-pressed", "true");
  }
  await list.evaluate(element => { element.scrollTop = 200; });
  await expect.poll(() => chart.evaluate(element => element.scrollTop)).toBe(200);
  await chart.evaluate(element => { element.scrollTop = 100; });
  await expect.poll(() => list.evaluate(element => element.scrollTop)).toBe(100);
  const row = page.locator("[data-gantt-row]").first();
  const rowId = await row.getAttribute("data-gantt-row");
  const listBox = await row.boundingBox();
  const barBox = await page.locator(`.bar-wrapper[data-id="${rowId}"] .bar`).boundingBox();
  expect(Math.abs(listBox.y + listBox.height / 2 - barBox.y - barBox.height / 2)).toBeLessThan(2);
  await expect(page.getByRole("button", { name: "Localizar no cronograma: Plan next delivery", exact: true })).toBeVisible();
  expect(await page.evaluate(() => window.ganttXss)).toBeUndefined();
  await expect(page.locator("#project-gantt image, #project-gantt img")).toHaveCount(0);
  await page.getByLabel("Pesquisar", { exact: true }).fill("tarefa inexistente");
  await page.getByRole("button", { name: "Filtrar", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Nenhum item programado" })).toBeVisible();
  await expect(page.locator("[data-gantt-scale]")).toBeDisabled();
  for (const tab of ["kanban", "gantt"]) {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`${projectURL}/${tab}/`);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    if (tab === "kanban") {
      const card = page.locator(`[data-task="${fixture.c}"]`);
      await card.locator("summary").click();
      await expect(card.locator("select[name=target_status]")).toBeVisible();
    } else {
      await page.getByRole("button", { name: "Localizar no cronograma: Prepare integration", exact: true }).click();
      await expect(page.locator("[data-gantt-selection]")).toContainText("Prepare integration");
    }
  }
  expect(errors).toEqual([]);
});

test("collapsing hierarchy keeps groups, selection, and bars synchronized", async ({ page }) => {
  const tasks = [
    { id: "stage", name: "Planejamento", group: true, type: "PACKAGE", ancestors: "" },
    { id: "activity", name: "Requisitos", group: true, type: "ACTIVITY", ancestors: "stage" },
    { id: "child", name: "Entrevistas", group: false, type: "ACTIVITY", ancestors: "activity stage" },
    { id: "milestone", name: "Aprovação", group: false, type: "MILESTONE", ancestors: "" },
  ].map(task => ({ ...task, start: "2026-09-09", end: "2026-09-09", progress: 0,
    status_label: "A fazer", assignee_name: "Equipe", priority_label: "Normal", url: "#",
    custom_class: "project-status-todo", dependencies: task.id === "milestone" ? ["child"] : [],
  }));
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.setContent(`<div class="project-timeline"><div data-hierarchy-controls><button data-hierarchy-all="expand">Expandir tudo</button><button data-hierarchy-all="collapse">Recolher tudo</button></div>
    <select data-gantt-scale><option>Week</option><option>Month</option></select><button data-gantt-start>Início</button><button data-gantt-today>Hoje</button>
    <div class="project-gantt-layout"><div class="project-gantt-list" data-gantt-list><div class="project-gantt-list-heading">Tarefas</div>${tasks.map(task => `<div class="project-gantt-row" data-gantt-row="${task.id}" data-hierarchy-row="${task.id}" data-ancestors="${task.ancestors}"><button data-hierarchy-toggle="${task.id}" data-title="${task.name}" aria-expanded="true"><span>▾</span></button>${task.name}<button data-gantt-locate="${task.id}">Localizar</button></div>`).join("")}</div><div id="project-gantt"></div></div>
    <div data-gantt-selection></div><script type="application/json" id="project-gantt-data">${JSON.stringify(tasks)}</script><script type="application/json" id="project-calendar-data">[]</script></div>`);
  await page.addStyleTag({ path: "static/vendor/frappe-gantt.css" });
  await page.addStyleTag({ path: "static/css/project-workspace.css" });
  await page.addScriptTag({ path: "static/vendor/frappe-gantt.umd.js" });
  await page.addScriptTag({ path: "static/js/gantt-groups.js" });
  await page.addScriptTag({ path: "static/js/gantt-row-window.js" });
  await page.addScriptTag({ path: "static/js/project-workspace.js" });
  await page.locator('[data-gantt-locate="child"]').click();
  const group = page.locator('[data-hierarchy-toggle="activity"]');
  await group.focus();
  await page.keyboard.press("Enter");
  await expect(group).toHaveAttribute("aria-expanded", "false");
  await expect(page.locator('[data-gantt-row="child"]')).toBeHidden();
  await expect(page.locator(".bar-wrapper")).toHaveCount(3);
  await expect(page.locator("[data-gantt-selection]")).toContainText("Requisitos");
  await page.locator('[data-hierarchy-toggle="stage"]').click();
  await expect(page.locator(".bar-wrapper")).toHaveCount(2);
  await page.locator('[data-hierarchy-toggle="stage"]').click();
  await expect(page.locator(".bar-wrapper")).toHaveCount(3);
  await page.locator('[data-hierarchy-all="expand"]').click();
  await expect(page.locator(".bar-wrapper")).toHaveCount(4);
  await page.locator('[data-hierarchy-all="collapse"]').click();
  await page.locator("[data-gantt-scale]").selectOption("Month");
  await expect(page.locator(".bar-wrapper")).toHaveCount(2);
  await expect(page.locator('.bar-wrapper[data-id="milestone"] .bar')).toHaveAttribute("width", "14");
  const rowBox = await page.locator('[data-gantt-row="stage"]').boundingBox();
  const barBox = await page.locator('.bar-wrapper[data-id="stage"] .bar').boundingBox();
  expect(Math.abs(rowBox.y + rowBox.height / 2 - barBox.y - barBox.height / 2)).toBeLessThan(2);
  expect(errors).toEqual([]);
});

test("Kanban fits the viewport, scrolls by column, and restores expansion", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.setContent(`<main class="management-content">
    <div class="content-heading"><h1>Projeto de teste</h1></div>
    <nav class="ui-tabs ui-tabs-line mb-6">Kanban</nav>
    <form class="filter-toolbar mb-4"><input placeholder="Pesquisar"></form>
    <div class="project-summary">30 tarefas</div>
    <section class="project-board-view" data-project-viewport>
      <div class="project-view-toolbar"><h2>Quadro de tarefas</h2><button data-project-expand aria-label="Expandir quadro" hidden><span data-action-label>Expandir quadro</span></button><span data-project-expand-message></span></div>
      <div class="project-board" data-project-board>${["A fazer", "Concluída"].map(label => `<section class="project-column project-status-todo"><header class="project-column-heading"><h3>${label}</h3></header><div class="project-column-cards" tabindex="0">${Array.from({ length: 15 }, (_, index) => `<article class="project-card"><h4>Tarefa ${index}</h4><p>Descrição da tarefa</p></article>`).join("")}</div></section>`).join("")}</div>
    </section></main>`);
  for (const path of ["static/css/govtic.css", "static/css/project-workspace.css"]) await page.addStyleTag({ path });
  await page.addScriptTag({ path: "static/js/project-workspace.js" });
  const viewport = page.locator("[data-project-viewport]");
  const cards = page.locator(".project-column-cards").first();
  const heading = page.locator(".project-column-heading").first();
  for (const height of [900, 720]) {
    await page.setViewportSize({ width: 1440, height });
    await expect.poll(async () => { const box = await viewport.boundingBox(); return Math.abs(box.y + box.height - (height - 24)); }).toBeLessThan(2);
  }
  const before = await heading.boundingBox();
  await cards.hover();
  await page.mouse.wheel(0, 500);
  let previousScroll = -1, settledSamples = 0;
  await expect.poll(async () => {
    const current = await cards.evaluate(element => element.scrollTop);
    settledSamples = current === previousScroll ? settledSamples + 1 : 0;
    previousScroll = current;
    return current > 0 && settledSamples >= 3;
  }, { intervals: [100] }).toBe(true);
  expect((await heading.boundingBox()).y).toBe(before.y);
  expect(await page.evaluate(() => window.scrollY)).toBe(0);
  expect(await page.locator(".project-column-cards").last().evaluate(element => element.scrollTop)).toBe(0);
  const scroll = await cards.evaluate(element => element.scrollTop);
  await page.getByRole("button", { name: "Expandir quadro" }).click();
  await expect(viewport).toHaveAttribute("data-project-view-mode", "workspace");
  await expect(viewport).toHaveAttribute("data-project-view-mode", "workspace");
  await page.getByRole("button", { name: "Contrair" }).click();
  await expect(page.getByRole("button", { name: "Expandir quadro" })).toBeFocused();
  expect(await cards.evaluate(element => element.scrollTop)).toBe(scroll);
  await page.setViewportSize({ width: 390, height: 844 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("filters preserve package roles and hide overlays without visible tasks", async ({ page }) => {
  test.skip(!process.env.PROJECT_WORKSPACE_FIXTURE, "Requires a project fixture in an isolated database");
  const fixture = JSON.parse(fs.readFileSync(process.env.PROJECT_WORKSPACE_FIXTURE, "utf8"));
  const baseURL = process.env.ACCEPTANCE_BASE_URL;
  await page.context().addCookies([{ name: "sessionid", value: fixture.session, url: baseURL }]);
  await page.goto(`/manage/portfolio/projects/${fixture.project}/views/gantt/?q=Portal+package`);
  await expect(page.locator(".bar-wrapper")).toHaveCount(1);
  await expect(page.locator(".project-work-package")).toHaveCount(1);
  await expect(page.locator(".project-delivery-summary, [data-package-shadow]")).toHaveCount(0);
  await page.getByRole("button", { name: "Editar Gantt", exact: true }).click();
  await expect(page.locator(".bar-wrapper")).toHaveCount(1);
  await expect(page.locator(".project-work-package")).toHaveCount(1);
  await expect(page.locator(".project-delivery-summary, [data-package-shadow]")).toHaveCount(0);
});
