const fs = require("node:fs");
const { test, expect } = require("@playwright/test");
const { loadTranslations } = require("./helpers");

test.beforeEach(async ({ page }) => loadTranslations(page));
const taskURL = "http://workspace.test/manage/tasks/11111111-1111-1111-1111-111111111111/";
const styles = ["static/css/igovmanager.css", "static/css/project-workspace.css"].map(path => fs.readFileSync(path, "utf8")).join("\n");
const scripts = ["static/js/project-workspace.js", "static/js/project-task-dialog.js"].map(path => fs.readFileSync(path, "utf8")).join("\n");
async function setup(page) {
  await page.route("http://workspace.test/project/", route => route.fulfill({ contentType: "text/html; charset=utf-8", body: `<!doctype html><meta charset="utf-8"><style>${styles}
    .management-main {margin-left:220px} .topbar {height:70px} @media(max-width:600px){.management-main{margin-left:0}}
    </style><div class="management-main"><header class="topbar"><button>Menu</button></header><main class="management-content">
    <h1>Project</h1><input placeholder="Filter"><section class="project-board-view" data-project-viewport="project:kanban">
    <div class="project-view-toolbar"><h2>Task board</h2><button data-project-expand aria-label="Expand board" hidden><span data-action-label>Expand board</span></button><span data-project-expand-message role="status"></span></div>
    <label><input type="checkbox" data-board-compact>Compact cards</label><div data-project-board class="project-board"><section class="project-column"><header>Tasks</header><div class="project-column-cards">
    <article data-task="one"><h4><a href="${taskURL}">Task</a></h4></article><div style="height:1200px">Other cards</div></div></section></div></section><dialog data-move-dialog><textarea></textarea></dialog><p data-board-announcement></p></main></div><script>${scripts}</script>` }));
  await page.route(`${taskURL}**`, route => {
    const edit = route.request().url().endsWith("edit/");
    return route.fulfill({ contentType: "text/html; charset=utf-8", body: `<div data-project-task-content><h1>Task</h1>${edit ? '<form method="post"><label>Title<input name="title" value="Task"></label><button>Save</button></form>' : `<a href="${taskURL}edit/">Edit</a><form method="post" action="${taskURL}comment/"><textarea aria-label="Comment" name="body"></textarea><button>Comment</button></form><a href="/source/">Open source</a><a href="${taskURL}attachments/id/download/">Download</a>`}</div>` });
  });
  await page.goto("http://workspace.test/project/");
}
async function mode(page, value) {
  if (value === "normal") return;
  await page.getByRole("button", { name: "Expand board", exact: true }).click();
}
for (const value of ["normal", "workspace"]) {
  test(`details and failures preserve the form and ${value} mode`, async ({ page }) => {
    await setup(page); await mode(page, value);
    await page.getByRole("link", { name: "Task", exact: true }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.getByRole("heading", { name: "Task", exact: true })).toBeVisible();
    await expect(dialog.getByRole("link", { name: "Open source" })).toHaveAttribute("target", "_blank");
    await expect(dialog.getByRole("link", { name: "Download" })).not.toHaveAttribute("target");
    await dialog.getByLabel("Comment").fill("Preserved text");
    await page.route(`${taskURL}comment/`, route => route.fulfill({ contentType: "text/html; charset=utf-8", body: '<div data-project-task-content><div data-error-message class="ui-alert-danger">Comment rejected.</div></div>' }));
    await dialog.getByRole("button", { name: "Comment", exact: true }).click();
    await expect(dialog.getByRole("status")).toContainText("Comment rejected");
    await expect(dialog.getByLabel("Comment")).toHaveValue("Preserved text");
    page.once("dialog", popup => popup.accept());
    await page.keyboard.press("Escape");
    await expect(dialog).toHaveCount(0);
    await expect(page.locator("[data-project-viewport]")).toHaveAttribute("data-project-view-mode", value);
    await expect(page.getByRole("link", { name: "Task", exact: true })).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(page.locator("[data-project-viewport]")).toHaveAttribute("data-project-view-mode", value);
  });
}
test("limits, menus, small screens, and persistence after editing", async ({ page }) => {
  await setup(page); await mode(page, "workspace");
  const viewport = page.locator("[data-project-viewport]");
  expect(await viewport.boundingBox()).toMatchObject({ x: 220, y: 70, width: 1060, height: 650 });
  await expect(page.getByRole("button", { name: "Menu", exact: true })).toBeEnabled();
  expect(await page.getByPlaceholder("Filter").evaluate(element => !!element.closest("[inert]"))).toBe(true);
  await page.locator(".management-main").evaluate(element => { element.style.marginLeft = "80px"; });
  await expect.poll(async () => (await viewport.boundingBox()).x).toBe(80);
  await expect(page.locator("[data-project-fullscreen]")).toHaveCount(0);
  await page.getByRole("link", { name: "Task", exact: true }).click();
  await page.getByRole("link", { name: "Edit", exact: true }).click();
  await page.getByLabel("Title", { exact: true }).fill("Updated");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(page.getByRole("dialog").getByRole("status")).toBeEmpty();
  await page.getByRole("button", { name: "Back to the board", exact: true }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(viewport).toHaveAttribute("data-project-view-mode", "workspace");
  await expect(page.getByRole("link", { name: "Task", exact: true })).toBeFocused();
  await page.setViewportSize({ width: 390, height: 844 });
  await expect.poll(() => viewport.boundingBox()).toMatchObject({ x: 0, y: 70, width: 390, height: 774 });
  await page.screenshot({ path: test.info().outputPath("project-workspace-mobile.png") });
  await page.getByRole("button", { name: "Collapse", exact: true }).click();
  await page.reload();
  await expect(viewport).toHaveAttribute("data-project-view-mode", "normal");
});
test("drafts allow reading but require resolution before editing", async ({ page }) => {
  await setup(page); await mode(page, "workspace");
  await page.locator("[data-project-viewport]").evaluate(element => { element.dataset.ganttPending = "true"; });
  await page.getByRole("link", { name: "Task", exact: true }).click();
  await expect(page.getByRole("button", { name: "Comment", exact: true })).toBeDisabled();
  await page.getByRole("link", { name: "Edit", exact: true }).dispatchEvent("click");
  await expect(page.getByRole("dialog").getByRole("status")).toContainText("Apply or discard");
  await page.getByRole("button", { name: "Back to schedule", exact: true }).click();
  await expect(page.locator("[data-project-viewport]")).toHaveAttribute("data-project-view-mode", "workspace");
});
test("validation links focus fields without reloading or losing values", async ({ page }) => {
  await setup(page); await mode(page, "workspace");
  await page.route(`${taskURL}edit/`, route => {
    if (route.request().method() !== "POST") return route.fallback();
    return route.fulfill({ contentType: "text/html; charset=utf-8", body: '<div data-project-task-content data-form-invalid><div class="ui-alert-danger" data-error-summary tabindex="-1"><a href="#dialog-title-field">Title required</a></div><form method="post"><label>Title<input id="dialog-title-field" name="title"></label><button>Save</button></form></div>' });
  });
  await page.getByRole("link", { name: "Task", exact: true }).click();
  await page.getByRole("link", { name: "Edit", exact: true }).click();
  await page.getByLabel("Title", { exact: true }).fill("");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(page.locator("[data-form-invalid]")).toBeVisible();
  await page.getByLabel("Title", { exact: true }).fill("Correction in progress");
  await page.getByRole("link", { name: "Title required", exact: true }).click();
  await expect(page.getByLabel("Title", { exact: true })).toBeFocused();
  await expect(page.getByLabel("Title", { exact: true })).toHaveValue("Correction in progress");
  await expect(page).toHaveURL("http://workspace.test/project/");
  await expect(page.locator("[data-project-viewport]")).toHaveAttribute("data-project-view-mode", "workspace");
});
