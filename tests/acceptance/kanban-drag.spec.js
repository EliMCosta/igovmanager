const { test, expect } = require("@playwright/test");
const { loadTranslations, loadActionUI } = require("./helpers");
const runtimeErrors = new WeakMap();

test.afterEach(async ({ page }) => {
  expect(runtimeErrors.get(page) || [], "The board scripts must initialize without page errors").toEqual([]);
});

test.beforeEach(async ({ page }) => {
  const errors = [];
  runtimeErrors.set(page, errors);
  page.on("pageerror", error => errors.push(error.message));
  await loadTranslations(page);
  await page.route("**/kanban-fixture/", route => route.fulfill({ contentType: "text/html", body: "" }));
  await page.goto("/kanban-fixture/");
  await page.setContent(`
    <section class="project-board-view" data-project-viewport="test:kanban">
    <div class="project-view-toolbar">
    <div data-board-status-picker hidden><select><option value="">Select status</option></select></div>
    <label><input type="checkbox" data-board-compact>Compact</label>
    <button data-project-expand aria-label="Expand" hidden><span data-action-label>Expand</span></button>
    </div>
    <p class="project-board-announcement" data-board-announcement role="status"></p>
    <div class="project-board" data-project-board>
      ${["TODO", "IN_PROGRESS", "WAITING"].map((status, index) => `
        <section class="project-column project-status-todo" data-status="${status}">
          <header class="project-column-heading">${status}</header>
          <div class="project-column-cards">${index ? "" : ["a", "b"].map(id => `
            <article class="project-card" data-task="${id}">
              <div class="project-card-top"><span>Normal</span><span data-card-handle>⠿</span></div>
              <h4><a href="#${id}">Task ${id}</a></h4>
              <p class="project-card-meta">Owner</p>
              <details class="project-card-actions"><summary>Task actions</summary>
                <form class="project-card-form" method="post" action="/move/${id}">
                  <input name="version" value="1" type="hidden"><input name="before" type="hidden">
                  <select name="target_status"><option value="">Reorder</option><option value="IN_PROGRESS">Start</option><option value="WAITING" data-reason-required="true">Wait</option></select>
                  <p data-action-help></p><div data-action-reason><label>Justification</label><input name="justification"></div>
                  <button data-action-submit>Save</button>
                </form>
              </details>
            </article>`).join("")}</div>
        </section>`).join("")}
    </div>
    <dialog data-move-dialog><form method="dialog"><p data-move-description></p><textarea required></textarea><button value="confirm">Confirm</button><button value="cancel" formnovalidate>Cancel</button></form></dialog>
    </section>
  `);
  await page.addStyleTag({ path: "static/css/igovmanager.css" });
  await page.addStyleTag({ path: "static/css/project-workspace.css" });
  await page.evaluate(() => {
    window.moves = [];
    window.moveResponse = { status: 400, body: { message: "Start dependency pending." } };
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
  await loadActionUI(page);
  await page.addScriptTag({ path: "static/js/kanban.js" });
  await page.addScriptTag({ path: "static/js/project-workspace.js" });
});

test("execution is available without unauthorized reordering", async ({ page }) => {
  await page.locator('[data-task="a"] select[name="target_status"] option[value=""]').evaluate(option => {
    option.disabled = true;
    option.textContent = "Select an action";
  });
  await page.locator('[data-task="a"]').dragTo(page.locator('[data-task="b"]'));
  expect(await page.evaluate(() => window.moves)).toEqual([]);
  await expect(page.locator("[data-board-announcement]")).toHaveText(await page.evaluate(() => gettext("You do not have permission for this move. Check the options in Task actions.")));
  await page.locator('[data-task="a"]').dragTo(page.locator('[data-status="IN_PROGRESS"]'));
  await expect.poll(() => page.evaluate(() => window.moves.length)).toBe(1);
  expect((await page.evaluate(() => window.moves))[0].target_status).toBe("IN_PROGRESS");
});

for (const [name, source] of [["body", ".project-card-meta"], ["title", "h4 a"], ["handle", "[data-card-handle]"], ["actions summary", "summary"]]) {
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
  await page.locator("dialog textarea").fill("Awaiting validation");
  await page.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect.poll(() => page.evaluate(() => window.moves.at(-1))).toEqual({ version: "1", before: "", target_status: "WAITING", justification: "Awaiting validation" });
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
  await reason.fill("Reason for waiting");
  await reason.dragTo(page.locator("[data-status=WAITING] .project-column-cards"));
  await expect(page.getByRole("dialog")).not.toBeVisible();
  expect(await page.evaluate(() => window.moves)).toEqual([]);
  await page.locator("[data-task=a] .project-card-meta").dragTo(page.locator("[data-status=IN_PROGRESS] .project-column-cards"));
  await expect.poll(() => page.evaluate(() => window.moves)).toEqual([{ version: "1", before: "", target_status: "IN_PROGRESS", justification: "" }]);
});

test("show the server denial without assuming the old workflow", async ({ page }) => {
  await page.locator('[data-task=a] option[value=WAITING]').evaluate(option => {
    option.disabled = true;
    option.dataset.denial = "Transition disabled by the project manager.";
  });
  await page.locator("[data-task=a] .project-card-meta").dragTo(page.locator("[data-status=WAITING] .project-column-cards"));
  await expect(page.getByRole("status")).toHaveText("Transition disabled by the project manager.");
  await expect(page.getByRole("status")).toHaveClass(/is-error/);
  await expect(page.getByRole("status")).toBeInViewport();
  expect(await page.evaluate(() => window.moves)).toEqual([]);
});

for (const status of [400, 403, 409]) {
  test(`show error ${status} without leaving the board or moving the card`, async ({ page }) => {
    await page.evaluate(status => { window.moveResponse.status = status; }, status);
    const url = page.url();
    await page.locator("[data-task=a] .project-card-meta").dragTo(page.locator("[data-status=IN_PROGRESS] .project-column-cards"));
    await expect(page.getByRole("status")).toHaveText("Start dependency pending.");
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
  await expect(page.getByRole("status")).toHaveText("Start dependency pending.");
  await expect(page.getByRole("status")).toHaveClass(/is-error/);
  await card.locator("button").click();
  await expect(page.getByRole("status")).not.toHaveClass(/is-error/);
  await page.evaluate(() => window.releaseMove());
  await expect(page.getByRole("status")).toHaveClass(/is-error/);
  await page.evaluate(() => { window.moveNetworkError = true; });
  await card.locator("button").click();
  await expect(page.getByRole("status")).toContainText("Connection failure");
  await expect(card).toBeVisible();
});

test("move the card instantly and refresh the board in place after success", async ({ page }) => {
  const destination = "/kanban/?q=task";
  await page.evaluate(url => {
    window.holdMove = true;
    window.moveResponse = { status: 200, body: { url } };
    const board = document.querySelector("[data-project-board]").cloneNode(true);
    board.dataset.version = "2";
    board.querySelector("[data-status=IN_PROGRESS] .project-column-cards").prepend(board.querySelector("[data-task=a]"));
    const html = `<div id="flash-messages"><div class="ui-alert ui-alert-warning">Dependency warning</div></div>${board.outerHTML}`;
    const post = window.fetch;
    window.fetch = (target, options = {}) => options.method ? post(target, options) : Promise.resolve(new Response(html, { headers: { "Content-Type": "text/html" } }));
    window.toasts = [];
    window.govticToast = (message, tone) => window.toasts.push([message, tone]);
    history.replaceState = (state, title, target) => { window.replaced = target; };
  }, destination);
  await page.locator("[data-task=a] .project-card-meta").dragTo(page.locator("[data-status=IN_PROGRESS] .project-column-cards"));
  await expect(page.locator("[data-status=IN_PROGRESS] [data-task=a]")).toBeVisible();
  await page.evaluate(() => window.releaseMove());
  await expect(page.locator("[data-project-board]")).toHaveAttribute("data-version", "2");
  await expect(page.locator("[data-status=IN_PROGRESS] [data-task=a]")).toHaveCount(1);
  expect(await page.evaluate(() => window.toasts)).toEqual([["Dependency warning", "info"]]);
  expect(await page.evaluate(() => window.replaced)).toBe(new URL(destination, page.url()).href);
});

test("dependency popovers keep hover, focus and click behavior after repeated board refreshes", async ({ page }) => {
  await page.evaluate(() => {
    let version = 1;
    const board = document.querySelector("[data-project-board]").cloneNode(true);
    board.querySelector('[data-task="a"] h4').insertAdjacentHTML("afterend", `
      <button type="button" data-dependency-trigger popovertarget="dependency-a">Pending dependency</button>
      <div id="dependency-a" class="project-dependency-popover" popover>Predecessor must finish first</div>`);
    window.fetch = async (url, options = {}) => {
      if (options.method) return new Response(JSON.stringify({ url: "/kanban/" }), { headers: { "Content-Type": "application/json" } });
      board.dataset.version = String(++version);
      return new Response(board.outerHTML, { headers: { "Content-Type": "text/html" } });
    };
    history.replaceState = () => {};
  });
  for (const version of ["2", "3"]) {
    const card = page.locator('[data-task="a"]');
    await card.locator("summary").click();
    await card.locator('[name="target_status"]').selectOption("IN_PROGRESS");
    await card.locator("[data-action-submit]").click();
    await expect(page.locator("[data-project-board]")).toHaveAttribute("data-version", version);
    const trigger = card.locator("[data-dependency-trigger]");
    const popup = page.locator("#dependency-a");
    await trigger.hover();
    await expect(popup).toBeVisible();
    // Measure once the hovered card's lift transition has settled.
    await card.evaluate(element => Promise.all(element.getAnimations().map(animation => animation.finished)));
    const triggerBounds = await trigger.boundingBox();
    // Popover anchoring lands on sub-pixel offsets; a 1px tolerance keeps the check stable.
    expect(Math.abs((await popup.boundingBox()).y - (triggerBounds.y + triggerBounds.height + 6))).toBeLessThanOrEqual(1);
    await page.mouse.move(0, 0);
    await expect(popup).toBeHidden();
    await trigger.focus();
    await expect(popup).toBeVisible();
    await trigger.click();
    await expect(popup).toBeVisible();
    await page.mouse.move(0, 0);
    await page.locator("[data-board-compact]").focus();
    await expect(popup).toBeHidden();
  }
});

test("preserve the board when an expired session returns a login page", async ({ page }) => {
  await page.evaluate(() => { window.fetch = async () => new Response("<h1>Sign in</h1>", { headers: { "Content-Type": "text/html" } }); });
  const url = page.url();
  await page.locator("[data-task=a] .project-card-meta").dragTo(page.locator("[data-status=IN_PROGRESS] .project-column-cards"));
  await expect(page.getByRole("status")).toContainText("check your session");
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
