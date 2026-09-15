const { test, expect } = require("@playwright/test");
const { loadTranslations } = require("./helpers");

test.beforeEach(async ({ page }) => loadTranslations(page));

function fixture(kind = "tasks") {
  const ids = kind === "tasks" ? ["TODO", "IN_PROGRESS", "WAITING"] : ["", "sprint-a", "sprint-b"];
  const cards = ids.map((id, index) => `<section class="project-column project-status-todo" data-work-column="${id}">
    <header class="project-column-heading"><h2>${id || "Backlog disponível"}</h2></header>
    <div class="project-column-cards">${index === 0 ? ["a", "b"].map(item => `<article class="project-card" data-work-card="${item}" draggable="true">
      <h3><a href="#${item}">Cartão ${item}</a></h3><p>Responsável · Prazo</p>
      <details><summary>Ações</summary><form action="/move/${item}" method="post" data-work-form>
      <input type="hidden" name="version" value="v1">
      ${kind === "tasks" ? `<select name="action" aria-label="Ação"><option value="start">Iniciar</option><option value="wait">Aguardar</option></select>
      <div data-work-reason><label>Justificativa<textarea name="justification"></textarea></label></div>` : `<input name="operation" type="hidden" value="move"><input name="source" type="hidden" value=""><input name="item" type="hidden" value="${item}">
      <select name="destination" aria-label="Destino">${ids.map(id => `<option value="${id}">${id || "Backlog"}</option>`).join("")}</select>
      <select name="before" aria-label="Posição"><option value="">No fim</option><option value="${item === "a" ? "b" : "a"}" data-destination="">Antes do outro cartão</option></select>`}
      <button type="submit">Aplicar</button></form></details></article>`).join("") : '<p class="project-column-empty">Nenhum cartão.</p>'}</div>
    ${kind === "tasks" && index === 0 ? '<a href="?view=kanban&page_todo=2" data-work-more>Carregar mais</a>' : ""}</section>`).join("");
  return `<!doctype html><html><head><meta charset="utf-8"></head><body><div data-work-metrics>Indicadores atualizados</div><section data-work-board="${kind}"><p data-work-announcement role="status"></p><button data-work-refresh hidden>Atualizar quadro</button>
    <div class="project-board">${cards}</div><dialog data-work-dialog><form method="dialog"><label>Motivo<textarea required></textarea></label><button value="confirm">Confirmar</button><button value="cancel" formnovalidate>Cancelar</button></form></dialog></section></body></html>`;
}

async function setup(page, kind = "tasks") {
  const html = fixture(kind);
  await page.route("https://boards.test/**", route => route.fulfill({ contentType: "text/html; charset=utf-8", body: html }));
  await page.goto("https://boards.test/?view=kanban");
  await page.addStyleTag({ path: "static/css/project-workspace.css" });
  await page.evaluate(html => {
    window.moves = [];
    window.reads = [];
    window.responseStatus = 400;
    window.fetch = async (url, options = {}) => {
      if (options.method === "POST") {
        window.moves.push(Object.fromEntries(options.body));
        if (window.networkError) throw new TypeError("Falha de conexão");
        if (window.hold) await new Promise(resolve => { window.release = resolve; });
        return new Response(JSON.stringify({ message: window.responseStatus === 200 ? "Salvo." : "Movimentação recusada." }), { status: window.responseStatus, headers: { "Content-Type": "application/json" } });
      }
      window.reads.push(String(url));
      return new Response(html, { headers: { "Content-Type": "text/html" } });
    };
  }, html);
  await page.addScriptTag({ path: "static/js/kanban-drag-preview.js" });
  await page.addScriptTag({ path: "static/js/work-boards.js" });
}

for (const source of ["h3 a", "p"]) {
  test(`tasks: dragging by ${source} waits for persistence and displays errors`, async ({ page }) => {
    await setup(page);
    await page.locator(`[data-work-card="a"] ${source}`).dragTo(page.locator('[data-work-column="IN_PROGRESS"]'));
    await expect.poll(() => page.evaluate(() => window.moves.length)).toBe(1);
    expect((await page.evaluate(() => window.moves))[0]).toMatchObject({ action: "start", version: "v1" });
    await expect(page.locator('[data-work-column="TODO"] [data-work-card="a"]')).toHaveCount(1);
    await expect(page.getByRole("status")).toHaveText("Movimentação recusada.");
    await expect(page.getByRole("status")).toHaveClass(/is-error/);
    await expect(page.getByRole("status")).toBeInViewport();
  });
}

test("tasks: keyboard justification, cancellation, and submission", async ({ page }) => {
  await setup(page);
  await page.locator('[data-work-card="a"]').dragTo(page.locator('[data-work-column="WAITING"]'));
  await expect(page.locator("dialog")).toBeVisible();
  await page.getByRole("button", { name: "Cancelar", exact: true }).click();
  expect(await page.evaluate(() => window.moves)).toHaveLength(0);
  const card = page.locator('[data-work-card="a"]');
  await card.locator("summary").focus();
  await page.keyboard.press("Enter");
  await card.getByLabel("Ação").selectOption("wait");
  await card.getByLabel("Justificativa").fill("Aguardando retorno");
  await card.getByRole("button", { name: "Aplicar" }).focus();
  await page.keyboard.press("Enter");
  await expect.poll(() => page.evaluate(() => window.moves.length)).toBe(1);
  expect((await page.evaluate(() => window.moves))[0].justification).toBe("Aguardando retorno");
});

test("tasks: conflicts refresh the board and preserve filters", async ({ page }) => {
  await setup(page);
  await page.evaluate(() => { window.responseStatus = 409; });
  await page.locator('[data-work-card="a"]').dragTo(page.locator('[data-work-column="IN_PROGRESS"]'));
  await expect.poll(() => page.evaluate(() => window.reads.length)).toBe(1);
  expect((await page.evaluate(() => window.reads))[0]).toContain("view=kanban");
  await expect(page.getByRole("status")).toHaveText("Movimentação recusada.");
  await expect(page.getByRole("status")).toHaveClass(/is-error/);
});

test("tasks: loading more preserves the address and actions after refresh", async ({ page }) => {
  await setup(page);
  await page.locator("[data-work-metrics]").evaluate(node => { node.textContent = "Indicadores anteriores"; });
  await page.getByText("Carregar mais").click();
  await expect(page.locator("[data-work-metrics]")).toHaveText("Indicadores atualizados");
  await expect(page).toHaveURL(/page_todo=2/);
  await page.locator('[data-work-card="a"]').dragTo(page.locator('[data-work-column="IN_PROGRESS"]'));
  await expect.poll(() => page.evaluate(() => window.moves.length)).toBe(1);
});

test("tasks: prevent repeated submissions and recover after network failure", async ({ page }) => {
  await setup(page);
  await page.evaluate(() => { window.hold = true; });
  const card = page.locator('[data-work-card="a"]');
  await card.locator("summary").click();
  await card.getByRole("button").click();
  await expect(card.getByRole("button")).toBeDisabled();
  await page.evaluate(() => { window.release(); });
  await expect(card.getByRole("button")).toBeEnabled();
  await page.evaluate(() => { window.hold = false; window.networkError = true; });
  await card.getByRole("button").click();
  await expect(page.getByRole("button", { name: "Atualizar quadro" })).toBeVisible();
});

test("Scrum: dragging orders and transfers with source and version", async ({ page }) => {
  await setup(page, "scrum");
  await page.locator('[data-work-card="a"]').dragTo(page.locator('[data-work-card="b"]'));
  await expect.poll(() => page.evaluate(() => window.moves.length)).toBe(1);
  expect((await page.evaluate(() => window.moves))[0]).toMatchObject({ source: "", destination: "", before: "b", version: "v1" });
  await page.locator('[data-work-card="a"]').dragTo(page.locator('[data-work-column="sprint-a"]'));
  await expect.poll(() => page.evaluate(() => window.moves.length)).toBe(2);
  expect((await page.evaluate(() => window.moves))[1]).toMatchObject({ source: "", destination: "sprint-a", before: "" });
});

test("Scrum: mobile actions and confirmation before updates", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await setup(page, "scrum");
  await page.evaluate(() => { window.responseStatus = 200; });
  const card = page.locator('[data-work-card="a"]');
  await card.locator("summary").click();
  await card.getByLabel("Destino").selectOption("sprint-b");
  await expect(card.locator('select[name="before"] option[value="b"]')).toBeDisabled();
  await card.getByRole("button").click();
  await expect.poll(() => page.evaluate(() => window.reads.length)).toBe(1);
  await expect(page.getByRole("status")).toHaveText("Salvo.");
});
