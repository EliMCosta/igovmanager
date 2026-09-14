const { test, expect } = require("@playwright/test");
const { loadTranslations } = require("./helpers");

test.beforeEach(async ({ page }) => {
  await loadTranslations(page);
  await page.setContent(`
    <label><input type="checkbox" data-board-compact>Compacto</label>
    <div class="project-board" data-project-board>
      ${["TODO", "IN_PROGRESS", "WAITING"].map((status, index) => `
        <section class="project-column project-status-todo" data-status="${status}">
          <header class="project-column-heading">${status}</header>
          <div class="project-column-cards">${index ? "" : ["a", "b"].map(id => `
            <article class="project-card" data-task="${id}">
              <div class="project-card-top"><span>Normal</span><span draggable="true" data-card-handle>⠿</span></div>
              <h4><a href="#${id}">Tarefa ${id}</a></h4>
              <p class="project-card-meta">Responsável</p>
              <details class="project-card-actions"><summary>Ações da tarefa</summary>
                <form class="project-card-form" method="post" action="/move/${id}">
                  <input name="version" value="1" type="hidden"><input name="before" type="hidden">
                  <select name="action"><option value="">Ordenar</option><option value="start">Iniciar</option><option value="wait">Aguardar</option></select>
                  <p data-action-help></p><div data-action-reason><label>Justificativa</label><input name="justification"></div>
                  <button data-action-submit>Salvar</button>
                </form>
              </details>
            </article>`).join("")}</div>
        </section>`).join("")}
    </div>
    <p class="project-board-announcement" data-board-announcement role="status"></p>
    <dialog data-move-dialog><form method="dialog"><p data-move-description></p><textarea required></textarea><button value="confirm">Confirmar</button><button value="cancel" formnovalidate>Cancelar</button></form></dialog>
  `);
  await page.addStyleTag({ path: "static/css/project-workspace.css" });
  await page.evaluate(() => {
    window.moves = [];
    window.moveResponse = { status: 400, body: { error: "Dependência pendente de início." } };
    window.fetch = async (url, options) => {
      window.moves.push(Object.fromEntries(options.body));
      if (window.moveNetworkError) throw new TypeError("Failed to fetch");
      if (window.holdMove) await new Promise(resolve => { window.releaseMove = resolve; });
      return new Response(JSON.stringify(window.moveResponse.body), {
        status: window.moveResponse.status,
        headers: { "Content-Type": "application/json" },
      });
    };
  });
  await page.addScriptTag({ path: "static/js/project-workspace.js" });
});

test("execution is available without unauthorized reordering", async ({ page }) => {
  await page.locator('[data-task="a"] select[name="action"] option[value=""]').evaluate(option => {
    option.disabled = true;
    option.textContent = "Selecione uma ação";
  });
  await page.locator('[data-task="a"]').dragTo(page.locator('[data-task="b"]'));
  expect(await page.evaluate(() => window.moves)).toEqual([]);
  await expect(page.locator("[data-board-announcement]")).toContainText("Movimentação indisponível");
  await page.locator('[data-task="a"]').dragTo(page.locator('[data-status="IN_PROGRESS"]'));
  await expect.poll(() => page.evaluate(() => window.moves.length)).toBe(1);
  expect((await page.evaluate(() => window.moves))[0].action).toBe("start");
});

for (const [name, source] of [["corpo", ".project-card-meta"], ["título", "h4 a"], ["alça", "[data-card-handle]"]]) {
  test(`drag by ${name} to another column`, async ({ page }) => {
    await page.locator(`[data-task=a] ${source}`).dragTo(page.locator("[data-status=IN_PROGRESS] .project-column-cards"));
    await expect.poll(() => page.evaluate(() => window.moves)).toEqual([{ version: "1", before: "", action: "start" }]);
    await expect(page.locator(".is-dragging, .is-drag-over")).toHaveCount(0);
  });
}

test("reorder within a column and require justification when waiting", async ({ page }) => {
  await page.locator("[data-task=b] .project-card-meta").dragTo(page.locator("[data-task=a] .project-card-top"));
  await expect.poll(() => page.evaluate(() => window.moves)).toEqual([{ version: "1", before: "a", action: "" }]);
  await page.locator("[data-task=a] h4 a").dragTo(page.locator("[data-status=WAITING] .project-column-cards"));
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.locator("dialog textarea").fill("Aguardando validação");
  await page.getByRole("button", { name: "Confirmar", exact: true }).click();
  await expect.poll(() => page.evaluate(() => window.moves.at(-1))).toEqual({ version: "1", before: "", action: "wait", justification: "Aguardando validação" });
});

test("title and action clicks remain functional", async ({ page }) => {
  await page.locator("[data-task=a] h4 a").click();
  await expect(page).toHaveURL(/#a$/);
  await page.locator("[data-task=a] summary").click();
  await expect(page.locator("[data-task=a] select")).toBeVisible();
  await page.locator("[data-task=a] select").selectOption("start");
  await page.locator("[data-task=a] [data-action-submit]").click();
  await expect.poll(() => page.evaluate(() => window.moves)).toEqual([{ version: "1", before: "", action: "start" }]);
});

test("selecting justification text does not start dragging", async ({ page }) => {
  await page.locator("[data-task=a] summary").click();
  await page.locator("[data-task=a] select").selectOption("wait");
  const reason = page.locator("[data-task=a] input[name=justification]");
  await reason.fill("Motivo da espera");
  await reason.dragTo(page.locator("[data-status=WAITING] .project-column-cards"));
  await expect(page.getByRole("dialog")).not.toBeVisible();
  expect(await page.evaluate(() => window.moves)).toEqual([]);
  await page.locator("[data-task=a] .project-card-meta").dragTo(page.locator("[data-status=IN_PROGRESS] .project-column-cards"));
  await expect.poll(() => page.evaluate(() => window.moves)).toEqual([{ version: "1", before: "", action: "start" }]);
});

test("explain why an unstarted task cannot move to waiting", async ({ page }) => {
  await page.locator('[data-task=a] option[value=wait]').evaluate(option => option.remove());
  await page.locator("[data-task=a] .project-card-meta").dragTo(page.locator("[data-status=WAITING] .project-column-cards"));
  await expect(page.getByRole("status")).toBeVisible();
  await expect(page.getByRole("status")).toContainText("precisa estar em andamento");
  await expect(page.getByRole("dialog")).not.toBeVisible();
  expect(await page.evaluate(() => window.moves)).toEqual([]);
});

for (const status of [400, 403, 409]) {
  test(`show error ${status} without leaving the board or moving the card`, async ({ page }) => {
    await page.evaluate(status => { window.moveResponse.status = status; }, status);
    const url = page.url();
    await page.locator("[data-task=a] .project-card-meta").dragTo(page.locator("[data-status=IN_PROGRESS] .project-column-cards"));
    await expect(page.getByRole("status")).toHaveText("Dependência pendente de início.");
    await expect(page.getByRole("status")).toBeVisible();
    await expect(page.locator("[data-status=TODO] [data-task=a]")).toBeVisible();
    expect(page.url()).toBe(url);
  });
}

test("prevent duplicate submissions and preserve the board on connection failure", async ({ page }) => {
  await page.evaluate(() => { window.holdMove = true; });
  const card = page.locator("[data-task=a]");
  await card.locator("summary").click();
  await card.locator("select").selectOption("start");
  await card.locator("button").click();
  await card.locator("button").click();
  expect(await page.evaluate(() => window.moves.length)).toBe(1);
  await expect(page.locator("[data-project-board]")).toHaveAttribute("aria-busy", "true");
  await page.evaluate(() => window.releaseMove());
  await expect(page.getByRole("status")).toHaveText("Dependência pendente de início.");
  await page.evaluate(() => { window.moveNetworkError = true; });
  await card.locator("button").click();
  await expect(page.getByRole("status")).toContainText("Falha de conexão");
  await expect(card).toBeVisible();
});

test("reload the filtered board after confirmed success", async ({ page }) => {
  const destination = "https://kanban.test/kanban/?q=tarefa";
  await page.route(destination, route => route.fulfill({ contentType: "text/html", body: "<h1>Quadro atualizado</h1>" }));
  await page.evaluate(url => { window.moveResponse = { status: 200, body: { url } }; }, destination);
  await page.locator("[data-task=a] .project-card-meta").dragTo(page.locator("[data-status=IN_PROGRESS] .project-column-cards"));
  await expect(page).toHaveURL(destination);
  await expect(page.getByRole("heading", { name: "Quadro atualizado" })).toBeVisible();
});

test("preserve the board when an expired session returns a login page", async ({ page }) => {
  await page.evaluate(() => { window.fetch = async () => new Response("<h1>Entrar</h1>", { headers: { "Content-Type": "text/html" } }); });
  const url = page.url();
  await page.locator("[data-task=a] .project-card-meta").dragTo(page.locator("[data-status=IN_PROGRESS] .project-column-cards"));
  await expect(page.getByRole("status")).toContainText("verifique sua sessão");
  expect(page.url()).toBe(url);
  await expect(page.locator("[data-status=TODO] [data-task=a]")).toBeVisible();
});
