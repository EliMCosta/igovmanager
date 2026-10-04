const { test, expect } = require("@playwright/test");
const { loadTranslations } = require("./helpers");

test.beforeEach(async ({ page }) => loadTranslations(page));

function fixture(kind = "tasks") {
  const ids = kind === "tasks" ? ["TODO", "IN_PROGRESS", "WAITING"] : ["", "sprint-a", "sprint-b"];
  const cards = ids.map((id, index) => `<section class="project-column project-status-todo" data-work-column="${id}">
    <header class="project-column-heading"><h2>${id || "Available backlog"}</h2></header>
    <div class="project-column-cards">${index === 0 ? ["a", "b"].map(item => `<article class="project-card" data-work-card="${item}" draggable="true">
      <h3><a href="#${item}">Card ${item}</a></h3><p>Assignee · Due date</p>
      <details><summary>Actions</summary><form action="/move/${item}" method="post" data-work-form>
      <input type="hidden" name="version" value="v1">
      ${kind === "tasks" ? `<select name="action" aria-label="Action"><option value="start">Start</option><option value="wait">Wait</option></select>
      <div data-work-reason><label>Justification<textarea name="justification"></textarea></label></div>` : `<input name="operation" type="hidden" value="move"><input name="source" type="hidden" value=""><input name="item" type="hidden" value="${item}">
      <select name="destination" aria-label="Destination">${ids.map(id => `<option value="${id}">${id || "Backlog"}</option>`).join("")}</select>
      <select name="before" aria-label="Position"><option value="">At the end</option><option value="${item === "a" ? "b" : "a"}" data-destination="">Before the other card</option></select>`}
      <button type="submit">Apply</button></form></details></article>`).join("") : '<p class="project-column-empty">No cards.</p>'}</div>
    ${kind === "tasks" && index === 0 ? '<a href="?view=kanban&page_todo=2" data-work-more>Load more</a>' : ""}</section>`).join("");
  return `<!doctype html><html><head><meta charset="utf-8"></head><body><div data-work-metrics>Indicators updated</div><section data-work-board="${kind}"><p data-work-announcement role="status"></p><button data-work-refresh hidden>Refresh board</button>
    <div class="project-board">${cards}</div><dialog data-work-dialog><form method="dialog"><label>Reason<textarea required></textarea></label><button value="confirm">Confirm</button><button value="cancel" formnovalidate>Cancel</button></form></dialog></section></body></html>`;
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
        if (window.networkError) throw new TypeError("Failed to fetch");
        if (window.hold) await new Promise(resolve => { window.release = resolve; });
        return new Response(JSON.stringify({ message: window.responseStatus === 200 ? "Saved." : "Move rejected." }), { status: window.responseStatus, headers: { "Content-Type": "application/json" } });
      }
      window.reads.push(String(url));
      return new Response(html, { headers: { "Content-Type": "text/html" } });
    };
  }, html);
  await page.addScriptTag({ path: "static/js/kanban.js" });
  await page.addScriptTag({ path: "static/js/work-boards.js" });
}

for (const source of ["h3 a", "p"]) {
  test(`tasks: dragging by ${source} moves instantly and reverts on errors`, async ({ page }) => {
    await setup(page);
    await page.evaluate(() => { window.hold = true; });
    await page.locator(`[data-work-card="a"] ${source}`).dragTo(page.locator('[data-work-column="IN_PROGRESS"]'));
    await expect(page.locator('[data-work-column="IN_PROGRESS"] [data-work-card="a"]')).toHaveCount(1);
    await page.evaluate(() => window.release());
    await expect.poll(() => page.evaluate(() => window.moves.length)).toBe(1);
    expect((await page.evaluate(() => window.moves))[0]).toMatchObject({ action: "start", version: "v1" });
    await expect(page.locator('[data-work-column="TODO"] [data-work-card="a"]')).toHaveCount(1);
    await expect(page.getByRole("status")).toHaveText("Move rejected.");
    await expect(page.getByRole("status")).toHaveClass(/is-error/);
    await expect(page.getByRole("status")).toBeInViewport();
  });
}

test("tasks: keyboard justification, cancellation, and submission", async ({ page }) => {
  await setup(page);
  await page.locator('[data-work-card="a"]').dragTo(page.locator('[data-work-column="WAITING"]'));
  await expect(page.locator("dialog")).toBeVisible();
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  // The card returns on the dialog's asynchronous close event; moving it would drop later focus.
  await expect(page.locator('[data-work-column="TODO"] [data-work-card="a"]')).toHaveCount(1);
  expect(await page.evaluate(() => window.moves)).toHaveLength(0);
  const card = page.locator('[data-work-card="a"]');
  await card.locator("summary").focus();
  await page.keyboard.press("Enter");
  await card.getByLabel("Action").selectOption("wait");
  await card.getByLabel("Justification").fill("Waiting for feedback");
  await card.getByRole("button", { name: "Apply" }).focus();
  await page.keyboard.press("Enter");
  await expect.poll(() => page.evaluate(() => window.moves.length)).toBe(1);
  expect((await page.evaluate(() => window.moves))[0].justification).toBe("Waiting for feedback");
});

test("tasks: conflicts refresh the board and preserve filters", async ({ page }) => {
  await setup(page);
  await page.evaluate(() => { window.responseStatus = 409; });
  await page.locator('[data-work-card="a"]').dragTo(page.locator('[data-work-column="IN_PROGRESS"]'));
  await expect.poll(() => page.evaluate(() => window.reads.length)).toBe(1);
  expect((await page.evaluate(() => window.reads))[0]).toContain("view=kanban");
  await expect(page.getByRole("status")).toHaveText("Move rejected.");
  await expect(page.getByRole("status")).toHaveClass(/is-error/);
});

test("tasks: loading more preserves the address and actions after refresh", async ({ page }) => {
  await setup(page);
  await page.locator("[data-work-metrics]").evaluate(node => { node.textContent = "Previous indicators"; });
  await page.getByText("Load more").click();
  await expect(page.locator("[data-work-metrics]")).toHaveText("Indicators updated");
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
  await expect(page.getByRole("button", { name: "Refresh board" })).toBeVisible();
  await expect(page.getByRole("status")).toHaveText("Connection failure. Refresh the board before trying again.");
});

test("tasks: a card shows it is saving, and dropping it on its own column is a quiet no-op", async ({ page }) => {
  await setup(page);
  await page.locator('[data-work-card="a"] h3 a').dragTo(page.locator('[data-work-column="TODO"]'));
  await expect(page.getByRole("status")).toHaveText("Move cancelled.");
  await expect(page.getByRole("status")).not.toHaveClass(/is-error/);
  expect(await page.evaluate(() => window.moves.length)).toBe(0);
  await page.evaluate(() => { window.hold = true; });
  await page.locator('[data-work-card="a"] h3 a').dragTo(page.locator('[data-work-column="IN_PROGRESS"]'));
  await expect(page.locator('[data-work-card="a"]')).toHaveAttribute("aria-busy", "true");
  await page.evaluate(() => window.release());
  await expect(page.getByRole("status")).toHaveText("Move rejected.");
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
  await card.getByLabel("Destination").selectOption("sprint-b");
  await expect(card.locator('select[name="before"] option[value="b"]')).toBeDisabled();
  await card.getByRole("button").click();
  await expect.poll(() => page.evaluate(() => window.reads.length)).toBe(1);
  await expect(page.getByRole("status")).toHaveText("Saved.");
});
