const fs = require("node:fs");
const { test, expect } = require("@playwright/test");
const { loadTranslations } = require("./helpers");

test.beforeEach(async ({ page }) => loadTranslations(page));
const taskURL = "http://workspace.test/management/tasks/11111111-1111-1111-1111-111111111111/";
const styles = ["static/css/govtic.css", "static/css/project-workspace.css"].map(path => fs.readFileSync(path, "utf8")).join("\n");
const scripts = ["static/js/project-workspace.js", "static/js/project-task-dialog.js"].map(path => fs.readFileSync(path, "utf8")).join("\n");
async function setup(page) {
  await page.route("http://workspace.test/project/", route => route.fulfill({ contentType: "text/html; charset=utf-8", body: `<!doctype html><meta charset="utf-8"><style>${styles}
    .management-main {margin-left:220px} .topbar {height:70px} @media(max-width:600px){.management-main{margin-left:0}}
    </style><div class="management-main"><header class="topbar"><button>Menu</button></header><main class="management-content">
    <h1>Projeto</h1><input placeholder="Filtro"><section class="project-board-view" data-project-viewport="project:kanban">
    <div class="project-view-toolbar"><h2>Quadro de tarefas</h2><button data-project-expand aria-label="Expandir quadro" hidden><span data-action-label>Expandir quadro</span></button><span data-project-expand-message role="status"></span></div>
    <label><input type="checkbox" data-board-compact>Cartões compactos</label><div data-project-board class="project-board"><section class="project-column"><header>Tarefas</header><div class="project-column-cards">
    <article data-task="one"><h4><a href="${taskURL}">Tarefa</a></h4></article><div style="height:1200px">Outros cartões</div></div></section></div></section><dialog data-move-dialog><textarea></textarea></dialog><p data-board-announcement></p></main></div><script>${scripts}</script>` }));
  await page.route(`${taskURL}**`, route => {
    const edit = route.request().url().endsWith("edit/");
    return route.fulfill({ contentType: "text/html; charset=utf-8", body: `<div data-project-task-content><h1>Tarefa</h1>${edit ? '<form method="post"><label>Título<input name="title" value="Tarefa"></label><button>Salvar</button></form>' : `<a href="${taskURL}edit/">Editar</a><form method="post" action="${taskURL}comment/"><textarea aria-label="Comentário" name="body"></textarea><button>Comentar</button></form><a href="/source/">Abrir origem</a><a href="${taskURL}attachments/id/download/">Baixar</a>`}</div>` });
  });
  await page.goto("http://workspace.test/project/");
}
async function mode(page, value) {
  if (value === "normal") return;
  await page.getByRole("button", { name: "Expandir quadro", exact: true }).click();
}
for (const value of ["normal", "workspace"]) {
  test(`details and failures preserve the form and ${value} mode`, async ({ page }) => {
    await setup(page); await mode(page, value);
    await page.getByRole("link", { name: "Tarefa", exact: true }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.getByRole("heading", { name: "Tarefa", exact: true })).toBeVisible();
    await expect(dialog.getByRole("link", { name: "Abrir origem" })).toHaveAttribute("target", "_blank");
    await expect(dialog.getByRole("link", { name: "Baixar" })).not.toHaveAttribute("target");
    await dialog.getByLabel("Comentário").fill("Texto preservado");
    await page.route(`${taskURL}comment/`, route => route.fulfill({ contentType: "text/html; charset=utf-8", body: '<div data-project-task-content><div data-error-message class="ui-alert-danger">Comentário recusado.</div></div>' }));
    await dialog.getByRole("button", { name: "Comentar", exact: true }).click();
    await expect(dialog.getByRole("status")).toContainText("Comentário recusado");
    await expect(dialog.getByLabel("Comentário")).toHaveValue("Texto preservado");
    page.once("dialog", popup => popup.accept());
    await page.keyboard.press("Escape");
    await expect(dialog).toHaveCount(0);
    await expect(page.locator("[data-project-viewport]")).toHaveAttribute("data-project-view-mode", value);
    await expect(page.getByRole("link", { name: "Tarefa", exact: true })).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(page.locator("[data-project-viewport]")).toHaveAttribute("data-project-view-mode", value);
  });
}
test("limits, menus, small screens, and persistence after editing", async ({ page }) => {
  await setup(page); await mode(page, "workspace");
  const viewport = page.locator("[data-project-viewport]");
  expect(await viewport.boundingBox()).toMatchObject({ x: 220, y: 70, width: 1060, height: 650 });
  await expect(page.getByRole("button", { name: "Menu", exact: true })).toBeEnabled();
  expect(await page.getByPlaceholder("Filtro").evaluate(element => !!element.closest("[inert]"))).toBe(true);
  await page.locator(".management-main").evaluate(element => { element.style.marginLeft = "80px"; });
  await expect.poll(async () => (await viewport.boundingBox()).x).toBe(80);
  await expect(page.locator("[data-project-fullscreen]")).toHaveCount(0);
  await page.getByRole("link", { name: "Tarefa", exact: true }).click();
  await page.getByRole("link", { name: "Editar", exact: true }).click();
  await page.getByLabel("Título", { exact: true }).fill("Atualizada");
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page.getByRole("dialog").getByRole("status")).toBeEmpty();
  await page.getByRole("button", { name: "Voltar ao quadro", exact: true }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(viewport).toHaveAttribute("data-project-view-mode", "workspace");
  await expect(page.getByRole("link", { name: "Tarefa", exact: true })).toBeFocused();
  await page.setViewportSize({ width: 390, height: 844 });
  await expect.poll(() => viewport.boundingBox()).toMatchObject({ x: 0, y: 70, width: 390, height: 774 });
  await page.screenshot({ path: test.info().outputPath("project-workspace-mobile.png") });
  await page.getByRole("button", { name: "Contrair", exact: true }).click();
  await page.reload();
  await expect(viewport).toHaveAttribute("data-project-view-mode", "normal");
});
test("drafts allow reading but require resolution before editing", async ({ page }) => {
  await setup(page); await mode(page, "workspace");
  await page.locator("[data-project-viewport]").evaluate(element => { element.dataset.ganttPending = "true"; });
  await page.getByRole("link", { name: "Tarefa", exact: true }).click();
  await expect(page.getByRole("button", { name: "Comentar", exact: true })).toBeDisabled();
  await page.getByRole("link", { name: "Editar", exact: true }).dispatchEvent("click");
  await expect(page.getByRole("dialog").getByRole("status")).toContainText("Aplique ou descarte");
  await page.getByRole("button", { name: "Voltar ao cronograma", exact: true }).click();
  await expect(page.locator("[data-project-viewport]")).toHaveAttribute("data-project-view-mode", "workspace");
});
test("validation links focus fields without reloading or losing values", async ({ page }) => {
  await setup(page); await mode(page, "workspace");
  await page.route(`${taskURL}edit/`, route => {
    if (route.request().method() !== "POST") return route.fallback();
    return route.fulfill({ contentType: "text/html; charset=utf-8", body: '<div data-project-task-content data-form-invalid><div class="ui-alert-danger" data-error-summary tabindex="-1"><a href="#dialog-title-field">Título obrigatório</a></div><form method="post"><label>Título<input id="dialog-title-field" name="title"></label><button>Salvar</button></form></div>' });
  });
  await page.getByRole("link", { name: "Tarefa", exact: true }).click();
  await page.getByRole("link", { name: "Editar", exact: true }).click();
  await page.getByLabel("Título", { exact: true }).fill("");
  await page.getByRole("button", { name: "Salvar", exact: true }).click();
  await expect(page.locator("[data-form-invalid]")).toBeVisible();
  await page.getByLabel("Título", { exact: true }).fill("Correção em andamento");
  await page.getByRole("link", { name: "Título obrigatório", exact: true }).click();
  await expect(page.getByLabel("Título", { exact: true })).toBeFocused();
  await expect(page.getByLabel("Título", { exact: true })).toHaveValue("Correção em andamento");
  await expect(page).toHaveURL("http://workspace.test/project/");
  await expect(page.locator("[data-project-viewport]")).toHaveAttribute("data-project-view-mode", "workspace");
});
