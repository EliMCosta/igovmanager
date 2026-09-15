const { test, expect } = require("@playwright/test");
const { loadTranslations } = require("./helpers");

test.beforeEach(async ({ page }) => {
  await loadTranslations(page);
  await page.setContent(`
    <section class="project-board-view" data-project-viewport="test:kanban">
    <div class="project-view-toolbar">
    <label><input type="checkbox" data-board-compact>Compacto</label>
    <button data-project-expand aria-label="Expandir" hidden><span data-action-label>Expandir</span></button>
    </div>
    <p class="project-board-announcement" data-board-announcement role="status"></p>
    <div class="project-board" data-project-board>
      ${["TODO", "IN_PROGRESS", "WAITING"].map((status, index) => `
        <section class="project-column project-status-todo" data-status="${status}">
          <header class="project-column-heading">${status}</header>
          <div class="project-column-cards">${index ? "" : ["a", "b"].map(id => `
            <article class="project-card" data-task="${id}">
              <div class="project-card-top"><span>Normal</span><span data-card-handle>⠿</span></div>
              <h4><a href="#${id}">Tarefa ${id}</a></h4>
              <p class="project-card-meta">Responsável</p>
              <details class="project-card-actions"><summary>Ações da tarefa</summary>
                <form class="project-card-form" method="post" action="/move/${id}">
                  <input name="version" value="1" type="hidden"><input name="before" type="hidden">
                  <select name="target_status"><option value="">Ordenar</option><option value="IN_PROGRESS">Iniciar</option><option value="WAITING" data-reason-required="true">Aguardar</option></select>
                  <p data-action-help></p><div data-action-reason><label>Justificativa</label><input name="justification"></div>
                  <button data-action-submit>Salvar</button>
                </form>
              </details>
            </article>`).join("")}</div>
        </section>`).join("")}
    </div>
    <dialog data-move-dialog><form method="dialog"><p data-move-description></p><textarea required></textarea><button value="confirm">Confirmar</button><button value="cancel" formnovalidate>Cancelar</button></form></dialog>
    </section>
  `);
  await page.addStyleTag({ path: "static/css/govtic.css" });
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
  await page.addScriptTag({ path: "static/js/kanban-drag-preview.js" });
  await page.addScriptTag({ path: "static/js/project-workspace.js" });
});

test("execution is available without unauthorized reordering", async ({ page }) => {
  await page.locator('[data-task="a"] select[name="target_status"] option[value=""]').evaluate(option => {
    option.disabled = true;
    option.textContent = "Selecione uma ação";
  });
  await page.locator('[data-task="a"]').dragTo(page.locator('[data-task="b"]'));
  expect(await page.evaluate(() => window.moves)).toEqual([]);
  await expect(page.locator("[data-board-announcement]")).toHaveText(await page.evaluate(() => gettext("You do not have permission for this move. Check the options in Task actions.")));
  await page.locator('[data-task="a"]').dragTo(page.locator('[data-status="IN_PROGRESS"]'));
  await expect.poll(() => page.evaluate(() => window.moves.length)).toBe(1);
  expect((await page.evaluate(() => window.moves))[0].target_status).toBe("IN_PROGRESS");
});

for (const [name, source] of [["corpo", ".project-card-meta"], ["título", "h4 a"], ["alça", "[data-card-handle]"]]) {
  test(`drag by ${name} to another column`, async ({ page }) => {
    await page.locator(`[data-task=a] ${source}`).dragTo(page.locator("[data-status=IN_PROGRESS] .project-column-cards"));
    await expect.poll(() => page.evaluate(() => window.moves)).toEqual([{ version: "1", before: "", target_status: "IN_PROGRESS", justification: "" }]);
    await expect(page.locator(".is-dragging, .is-drag-over")).toHaveCount(0);
  });
}

test("reorder within a column and require justification when waiting", async ({ page }) => {
  await page.locator("[data-task=b] .project-card-meta").dragTo(page.locator("[data-task=a] .project-card-top"));
  await expect.poll(() => page.evaluate(() => window.moves)).toEqual([{ version: "1", before: "a", target_status: "" }]);
  await page.locator("[data-task=a] h4 a").dragTo(page.locator("[data-status=WAITING] .project-column-cards"));
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.locator("dialog textarea").fill("Aguardando validação");
  await page.getByRole("button", { name: "Confirmar", exact: true }).click();
  await expect.poll(() => page.evaluate(() => window.moves.at(-1))).toEqual({ version: "1", before: "", target_status: "WAITING", justification: "Aguardando validação" });
});

for (const expanded of [false, true]) {
  test(`drop on the top of a column (expanded: ${expanded})`, async ({ page }) => {
    if (expanded) await page.locator('[data-project-expand]').click();
    await page.locator('[data-task=b] [data-card-handle]').dragTo(page.locator('[data-status=IN_PROGRESS]'), {
      targetPosition: { x: 100, y: 3 },
    });
    await expect.poll(() => page.evaluate(() => window.moves.length)).toBe(1);
  });

  test(`drag a lower card without shifting the board (expanded: ${expanded})`, async ({ page }) => {
    await page.setViewportSize({ width: 1600, height: 950 });
    if (expanded) await page.locator('[data-project-expand]').click();
    const source = page.locator('[data-task=b] [data-card-handle]');
    const destination = page.locator('[data-status=IN_PROGRESS] .project-column-cards');
    const before = await destination.boundingBox();
    await page.evaluate(() => {
      document.querySelector('[data-project-board]').addEventListener('dragstart', () => {
        window.dragColumnTop = document.querySelector('[data-status=IN_PROGRESS] .project-column-cards').getBoundingClientRect().top;
      });
    });
    await source.dragTo(destination);
    await expect.poll(() => page.evaluate(() => window.moves.length)).toBe(1);
    expect(await page.evaluate(() => window.dragColumnTop)).toBeCloseTo(before.y, 0);
    await expect(page.locator('.is-dragging, .is-drag-over')).toHaveCount(0);
  });
}

test("cancelled dragging clears the moving announcement", async ({ page }) => {
  await page.locator('[data-task=b] [data-card-handle]').dragTo(page.locator('[data-board-compact]'));
  expect(await page.evaluate(() => window.moves)).toEqual([]);
  const cancelled = await page.evaluate(() => gettext('Move cancelled.'));
  await expect(page.getByRole('status')).toHaveText(cancelled);
  await expect(page.locator('.is-dragging, .is-drag-over')).toHaveCount(0);
});

test("dropping in the gap between cards uses that position", async ({ page }) => {
  await page.evaluate(() => {
    const destination = document.querySelector('[data-status="IN_PROGRESS"] .project-column-cards');
    const first = document.querySelector('[data-task="b"]');
    const last = first.cloneNode(true);
    last.dataset.task = "c";
    destination.append(first, last);
  });
  const first = await page.locator('[data-task="b"]').boundingBox();
  const last = await page.locator('[data-task="c"]').boundingBox();
  const destination = page.locator('[data-status="IN_PROGRESS"] .project-column-cards');
  const bounds = await destination.boundingBox();
  await page.locator('[data-task="a"] .project-card-meta').dragTo(destination, {
    targetPosition: { x: bounds.width / 2, y: (first.y + first.height + last.y) / 2 - bounds.y },
  });
  await expect.poll(() => page.evaluate(() => window.moves)).toEqual([
    { version: "1", before: "c", target_status: "IN_PROGRESS", justification: "" },
  ]);
});

test("title and action clicks remain functional", async ({ page }) => {
  await page.locator("[data-task=a] h4 a").click();
  await expect(page).toHaveURL(/#a$/);
  await page.locator("[data-task=a] summary").click();
  await expect(page.locator("[data-task=a] select")).toBeVisible();
  await page.locator("[data-task=a] select").selectOption("IN_PROGRESS");
  await page.locator("[data-task=a] [data-action-submit]").click();
  await expect.poll(() => page.evaluate(() => window.moves)).toEqual([{ version: "1", before: "", target_status: "IN_PROGRESS", justification: "" }]);
});

test("selecting justification text does not start dragging", async ({ page }) => {
  await page.locator("[data-task=a] summary").click();
  await page.locator("[data-task=a] select").selectOption("WAITING");
  const reason = page.locator("[data-task=a] input[name=justification]");
  await reason.fill("Motivo da espera");
  await reason.dragTo(page.locator("[data-status=WAITING] .project-column-cards"));
  await expect(page.getByRole("dialog")).not.toBeVisible();
  expect(await page.evaluate(() => window.moves)).toEqual([]);
  await page.locator("[data-task=a] .project-card-meta").dragTo(page.locator("[data-status=IN_PROGRESS] .project-column-cards"));
  await expect.poll(() => page.evaluate(() => window.moves)).toEqual([{ version: "1", before: "", target_status: "IN_PROGRESS", justification: "" }]);
});

test("show the server denial without assuming the old workflow", async ({ page }) => {
  await page.locator('[data-task=a] option[value=WAITING]').evaluate(option => {
    option.disabled = true;
    option.dataset.denial = "Transição desativada pelo gestor do projeto.";
  });
  await page.locator("[data-task=a] .project-card-meta").dragTo(page.locator("[data-status=WAITING] .project-column-cards"));
  await expect(page.getByRole("status")).toHaveText("Transição desativada pelo gestor do projeto.");
  await expect(page.getByRole("status")).toHaveClass(/is-error/);
  await expect(page.getByRole("status")).toBeInViewport();
  expect(await page.evaluate(() => window.moves)).toEqual([]);
});

for (const status of [400, 403, 409]) {
  test(`show error ${status} without leaving the board or moving the card`, async ({ page }) => {
    await page.evaluate(status => { window.moveResponse.status = status; }, status);
    const url = page.url();
    await page.locator("[data-task=a] .project-card-meta").dragTo(page.locator("[data-status=IN_PROGRESS] .project-column-cards"));
    await expect(page.getByRole("status")).toHaveText("Dependência pendente de início.");
    await expect(page.getByRole("status")).toBeVisible();
    await expect(page.getByRole("status")).toHaveClass(/is-error/);
    await expect(page.getByRole("status")).toHaveCSS("font-weight", "600");
    const danger = await page.evaluate(() => {
      const probe = document.createElement('span');
      probe.style.color = 'var(--gov-danger)';
      document.body.append(probe);
      const color = getComputedStyle(probe).color;
      probe.remove();
      return color;
    });
    await expect(page.getByRole("status")).toHaveCSS("color", danger);
    await expect(page.locator("[data-status=TODO] [data-task=a]")).toBeVisible();
    expect(page.url()).toBe(url);
  });
}

test("prevent duplicate submissions and preserve the board on connection failure", async ({ page }) => {
  await page.evaluate(() => { window.holdMove = true; });
  const card = page.locator("[data-task=a]");
  await card.locator("summary").click();
  await card.locator("select").selectOption("IN_PROGRESS");
  await card.locator("button").click();
  await card.locator("button").click();
  expect(await page.evaluate(() => window.moves.length)).toBe(1);
  await expect(page.locator("[data-project-board]")).toHaveAttribute("aria-busy", "true");
  await page.evaluate(() => window.releaseMove());
  await expect(page.getByRole("status")).toHaveText("Dependência pendente de início.");
  await expect(page.getByRole("status")).toHaveClass(/is-error/);
  await card.locator("button").click();
  await expect(page.getByRole("status")).not.toHaveClass(/is-error/);
  await page.evaluate(() => window.releaseMove());
  await expect(page.getByRole("status")).toHaveClass(/is-error/);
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

test("drag preview preserves the grab point and stays visible outside the board", async ({ page }) => {
  await page.locator('[data-board-compact]').check();
  const card = page.locator('[data-task="b"]');
  await card.hover();
  const bounds = await card.boundingBox();
  const grab = { x: bounds.x + 80, y: bounds.y + 35 };
  await page.mouse.move(grab.x, grab.y);
  await page.mouse.down();
  await page.mouse.move(grab.x + 10, grab.y + 10);
  await page.mouse.move(grab.x + 20, grab.y + 20);
  const preview = page.locator('[data-kanban-drag-preview]');
  await expect(preview).toBeVisible();
  await expect(preview).toHaveCSS('opacity', '1');
  await expect(preview).toHaveCSS('pointer-events', 'none');
  const offset = await preview.boundingBox();
  expect(offset.width).toBeCloseTo(bounds.width, 0);
  expect(offset.height).toBeCloseTo(bounds.height, 0);
  for (const point of [{ x: 600, y: 250 }, { x: 800, y: 20 }]) {
    await page.mouse.move(point.x, point.y, { steps: 8 });
    await expect.poll(async () => Math.abs((await preview.boundingBox()).x - (point.x - 80))).toBeLessThan(2);
    await expect.poll(async () => Math.abs((await preview.boundingBox()).y - (point.y - 35))).toBeLessThan(2);
    await expect(preview).toBeVisible();
  }
  await page.screenshot({ path: test.info().outputPath('kanban-drag-preview.png') });
  await page.mouse.up();
  await expect(preview).toHaveCount(0);
  await expect(card).toBeVisible();
});
