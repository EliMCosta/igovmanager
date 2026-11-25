const { test, expect } = require("@playwright/test");
const AxeBuilder = require("@axe-core/playwright").default;
const { loadActionUI, loadTranslations } = require("./helpers");

test.beforeEach(async ({ page }) => loadTranslations(page));

async function setup(page, overrides = {}, edit = true) {
  const tasks = [
    { id: "stage", title: "Planning", type: "PACKAGE", group: true, parent: null },
    { id: "package", title: "Integration", type: "PACKAGE", group: true, parent: "stage" },
    { id: "first", title: "Prepare integration", type: "ACTIVITY", parent: "package" },
    { id: "second", title: "Validate integration", type: "ACTIVITY", parent: "package" },
    { id: "fixed", title: "Running task", type: "ACTIVITY", parent: "stage", status: "IN_PROGRESS" },
    { id: "milestone", title: "Publication", type: "MILESTONE", parent: "stage", end: "2026-09-09" },
  ].map(item => ({ start: "2026-09-09", end: "2026-09-11", status: "TODO", assignee: 1, assignee_name: "Team",
    scheduling_mode: "MANUAL", working_duration: null, earliest_start: null, deadline: null,
    capabilities: { manage: true, execute: true, cancel: true, assign: true, edit: true, dates: true, reason: "Dates unavailable", transitions: ["TODO", "IN_PROGRESS", "WAITING", "BLOCKED", "DONE", "CANCELLED"].map(target_status => ({target_status, label: target_status, allowed: true, reason_required: target_status === "CANCELLED"})) }, progress: 0, status_label: "To do", priority_label: "Normal", priority: "NORMAL", url: "#", dependencies: [], ...item }));
  if (overrides.groupFixture) {
    tasks.splice(4, 0, { ...tasks[3], id: "subtask", title: "Check validation", parent: "second" });
    tasks.find(task => task.id === "second").group = true;
  }
  for (const task of tasks) {
    const ancestors = []; let parent = tasks.find(item => item.id === task.parent);
    while (parent) { ancestors.push(parent.id); parent = tasks.find(item => item.id === parent.parent); }
    task.ancestors = ancestors.join(" ");
  }
  for (const task of tasks) task.structure_role = task.type === "PACKAGE" ? (task.parent ? "WORK_PACKAGE" : "DELIVERY") : task.type === "MILESTONE" ? "MILESTONE" : tasks.find(item => item.id === task.parent)?.type === "ACTIVITY" ? "SUBTASK" : "TASK";
  const data = { project: "test", version: "base-version", actor: 1, can_edit: true, can_create: true, new_task_capabilities: { manage: true, execute: true, cancel: true, assign: true }, start: "2026-09-01", end: "2026-12-31", tasks, dependencies: [],
    users: [{ id: 1, label: "Team" }], roles: [], capabilities: [], ...overrides };
  await page.goto("about:blank");
  await page.setContent(`<section class="project-timeline" style="--project-color: #287a73" data-project-viewport data-gantt-columns-user="1" data-gantt-columns-project="test">
    <div class="project-view-toolbar"><h2>Schedule</h2><div class="project-timeline-controls">
    <div data-hierarchy-controls><button data-hierarchy-all="expand">Expand all</button><button data-hierarchy-all="collapse">Collapse all</button></div>
    <select data-gantt-scale><option>Day</option><option selected>Week</option><option>Month</option></select><button data-gantt-start>Start</button><button data-gantt-today>Today</button><div data-gantt-zoom-controls hidden></div>
    <div data-gantt-editor-toolbar data-simulate-url="https://gantt.test/gantt/simulate/" data-apply-url="https://gantt.test/gantt/apply/" data-data-url="https://gantt.test/gantt/data/">
      <input type="hidden" name="csrfmiddlewaretoken" value="test"><button data-gantt-edit>Edit Gantt</button>
      <div data-gantt-edit-actions hidden><button data-gantt-new>New task</button><button data-gantt-undo>Undo</button><button data-gantt-redo>Redo</button><button data-gantt-discard>Exit edit mode</button><button data-gantt-review>Review and apply</button><button data-gantt-help>Shortcuts</button></div><span data-gantt-editor-message role="status"></span>
    </div>
    <button class="ui-button ui-button-small ui-button-icon" data-gantt-expand data-project-expand aria-pressed="false" hidden title="Expand Gantt" aria-label="Expand Gantt"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M9 3H3v6m12-6h6v6M3 15v6h6m6 0h6v-6"/></svg><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 9h6V3m6 0v6h6M9 21v-6H3m18 0h-6v6"/></svg><span class="sr-only" data-action-label>Expand Gantt</span></button><span class="sr-only" data-gantt-expand-message data-project-expand-message role="status"></span>
    </div></div>
    <div class="project-gantt-layout"><div class="project-gantt-list" data-gantt-list><div class="project-gantt-list-heading">Tasks</div>${tasks.map(task => `<div class="project-gantt-row" data-gantt-row="${task.id}" data-hierarchy-row="${task.id}" data-ancestors="${task.ancestors}"><button data-hierarchy-toggle="${task.id}" data-title="${task.title}" aria-expanded="true"><span>▾</span></button>${task.title}<button data-gantt-locate="${task.id}">Locate</button></div>`).join("")}</div><div id="project-gantt" tabindex="0"></div></div>
    <div data-gantt-selection></div>
    <script type="application/json" id="project-gantt-data">${JSON.stringify(tasks.map(task => ({ ...task, name: task.title })))}</script>
    <script type="application/json" id="project-calendar-data">[{"date":"2026-09-14","working":false}]</script>
    <script type="application/json" id="project-gantt-editor-data">${JSON.stringify(data)}</script></section>`);
  await page.addStyleTag({ path: "static/vendor/frappe-gantt.css" });
  await page.addStyleTag({ path: "static/css/igovmanager.css" });
  await page.addStyleTag({ path: "static/css/project-workspace.css" });
  await loadActionUI(page);
  await page.addScriptTag({ path: "static/vendor/frappe-gantt.umd.js" });
  await page.addScriptTag({ path: "static/js/gantt-dependencies.js" });
  await page.addScriptTag({ path: "static/js/gantt-groups.js" });
  await page.addScriptTag({ path: "static/js/gantt-row-window.js" });
  await page.addScriptTag({ path: "static/js/project-workspace.js" });
  await page.addScriptTag({ path: "static/js/gantt-columns.js" });
  await page.addScriptTag({ path: "static/js/gantt-editor.js" });
  if (edit) await page.getByRole("button", { name: "Edit Gantt", exact: true }).click();
  return data;
}

async function select(page, id) {
  await page.locator(`[data-gantt-row="${id}"] .project-gantt-locate`).click();
}

test("manager executes another owner's task in the draft", async ({ page }) => {
  await setup(page, { actor: 2 });
  await page.route("https://gantt.test/gantt/simulate/", route => route.fulfill({json: {conflicts: [], changes: [], transitions: {}, token: "review"}}));
  await select(page, "first");
  await page.keyboard.press("Enter");
  await page.getByRole("combobox", { name: "Change status", exact: true }).selectOption("IN_PROGRESS");
  await page.getByRole("button", { name: "Add to draft", exact: true }).click();
  await select(page, "first");
  await page.keyboard.press("Enter");
  await page.getByRole("combobox", { name: "Change status", exact: true }).selectOption("WAITING");
  await page.getByLabel("Justification (when required)").fill("Awaiting validation");
  await page.getByRole("button", { name: "Add to draft", exact: true }).click();
  await expect(page.locator("[data-gantt-editor-message]")).toContainText("2 pending changes");
});

test("editing respects execution, assignment, and cancellation permissions", async ({ page }) => {
  await setup(page, {
    can_create: false,
    tasks: [{ id: "first", title: "Restricted task", type: "ACTIVITY", parent: null,
      start: "2026-09-09", end: "2026-09-11", status: "TODO", assignee: 1,
      capabilities: { manage: true, execute: false, cancel: false, assign: false }, dependencies: [] }],
  });
  await expect(page.locator("[data-gantt-new]")).toBeDisabled();
  await select(page, "first");
  await page.keyboard.press("Enter");
  await expect(page.getByRole("combobox", { name: "Owner", exact: true })).toBeDisabled();
  await expect(page.getByLabel("Title", { exact: true })).toBeEnabled();
  await expect(page.getByRole("combobox", { name: "Change status", exact: true }).locator("option")).toHaveCount(1);
});

test("assignment uses the selected task's eligible owners and retains its current owner", async ({ page }) => {
  const activity = { title: "Cross-unit task", type: "ACTIVITY", parent: null, unit: "executor",
    start: "2026-09-09", end: "2026-09-11", status: "TODO", assignee: 3, assignee_name: "Current owner",
    capabilities: { manage: true, assign: true }, dependencies: [] };
  await setup(page, {
    users: [{ id: 1, label: "Lead unit member" }],
    users_by_unit: { executor: [{ id: 2, label: "Executor unit member" }, { id: 4, label: "Other executor" }] },
    assignment_groups: [[{ id: 2, label: "Executor unit member" }]],
    tasks: [{ ...activity, id: "first" }, { ...activity, id: "second", assignment_group: 0, required_role: "specialist" }],
  });
  await select(page, "first");
  await page.keyboard.press("Enter");
  const owner = page.getByRole("combobox", { name: "Owner", exact: true });
  await expect(owner.locator("option")).toHaveText(["Task pool", "Executor unit member", "Other executor", "Current owner"]);
  await page.keyboard.press("Escape");
  await select(page, "second");
  await page.keyboard.press("Enter");
  await expect(owner.locator("option")).toHaveText(["Task pool", "Executor unit member", "Current owner"]);
  await expect(owner).toHaveValue("3");
  await owner.selectOption("2");
  await page.getByRole("button", { name: "Add to draft", exact: true }).click();
  await expect(page.locator("[data-gantt-selection]")).toContainText("Executor unit member");
});

test("expanded Gantt uses the viewport and preserves edits after restoration", async ({ page }) => {
  await setup(page);
  await page.locator(".project-timeline").evaluate(element => {
    const heading = document.createElement("header");
    heading.style.height = "180px";
    heading.textContent = "Project / Schedule";
    element.before(heading);
  });
  // Short windows retain usable rows and scroll; a taller window can fit the whole workspace.
  await expect.poll(async () => (await page.locator('.project-gantt-layout').boundingBox()).height).toBeGreaterThanOrEqual(460);
  await page.setViewportSize({ width: 1440, height: 1100 });
  await expect.poll(async () => {
    const box = await page.locator(".project-timeline").boundingBox();
    return Math.abs(box.y + box.height - (await page.evaluate(() => innerHeight)) + 24);
  }).toBeLessThan(2);
  await page.locator("[data-gantt-scale]").selectOption("Month");
  await select(page, "first");
  await page.keyboard.press("Alt+ArrowRight");
  const container = page.locator("#project-gantt .gantt-container");
  const original = await container.boundingBox();
  await page.getByRole("button", { name: "Expand Gantt", exact: true }).click();
  await expect(page.locator(".project-timeline")).toHaveAttribute("data-project-view-mode", "workspace");
  expect(await page.evaluate(() => document.fullscreenElement)).toBeNull();
  await expect(page.locator("[data-project-fullscreen]")).toHaveCount(0);
  await expect.poll(async () => (await page.locator(".project-timeline").boundingBox()).height).toBe(await page.evaluate(() => innerHeight));
  const restore = page.getByRole("button", { name: "Collapse", exact: true });
  await expect(restore).toHaveAttribute("aria-pressed", "true");
  await expect(restore.locator("svg").nth(1)).toBeVisible();
  await expect(restore.locator("svg").first()).toBeHidden();
  expect((await container.boundingBox()).height).toBeGreaterThan(original.height);
  expect(Math.abs((await page.locator("[data-gantt-list]").boundingBox()).height - (await container.boundingBox()).height)).toBeLessThan(2);
  await page.locator("[data-gantt-scale]").selectOption("Week");
  await restore.click();
  await expect(page.locator("[data-gantt-expand]")).toHaveAttribute("aria-pressed", "false");
  await expect(page.locator("[data-gantt-expand]")).toBeFocused();
  await expect(page.locator("[data-gantt-scale]")).toHaveValue("Week");
  await expect(page.locator("[data-gantt-editor-message]")).toContainText("1 pending change");
  await expect(page.locator("[data-gantt-expand-message]")).toContainText("The browser does not allow saving");
  expect((await container.boundingBox()).height).toBe(original.height);
  expect(Math.abs((await page.locator("[data-gantt-list]").boundingBox()).height - original.height)).toBeLessThan(2);
  await page.getByRole("button", { name: "Expand Gantt", exact: true }).click();
  await expect(restore).toHaveAttribute("aria-pressed", "true");
  await page.keyboard.press("Escape");
  await expect(page.locator(".project-timeline")).toHaveAttribute("data-project-view-mode", "workspace");
  await restore.click();
  await expect(page.locator("[data-gantt-expand]")).toHaveAttribute("aria-pressed", "false");
});

for (const scale of ["Day", "Week", "Month"]) {
  test(`compact mouse and keyboard editing at ${scale} scale`, async ({ page }) => {
    const errors = []; page.on("pageerror", error => errors.push(error.message));
    await setup(page);
    await page.locator("[data-gantt-scale]").selectOption(scale);
    await select(page, "first");
    const row = await page.locator('[data-gantt-row="first"]').boundingBox();
    const bar = await page.locator('.bar-wrapper[data-id="first"] .bar').boundingBox();
    expect(row.height).toBe(48); await expect(page.locator('.bar-wrapper[data-id="first"] .bar')).toHaveAttribute("height", "20");
    expect(Math.abs(row.y + row.height / 2 - bar.y - bar.height / 2)).toBeLessThan(2);
    await page.keyboard.press("Alt+ArrowRight");
    await expect(page.locator("[data-gantt-selection]")).toContainText("2026-09-10 → 2026-09-15");
    await page.keyboard.press("Control+z");
    await expect(page.locator("[data-gantt-selection]")).toContainText("2026-09-09 → 2026-09-11");
    await page.keyboard.press("Control+Shift+z");
    await expect(page.locator("[data-gantt-selection]")).toContainText("2026-09-10 → 2026-09-15");
    const handle = page.locator('.bar-wrapper[data-id="first"] [data-gesture="right"]');
    await handle.scrollIntoViewIfNeeded(); const box = await handle.boundingBox();
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.mouse.down(); await page.mouse.move(box.x + 45, box.y + box.height / 2, { steps: 5 });
    await expect(page.locator(".gantt-drag-preview")).toBeVisible();
    await page.mouse.up();
    await expect(page.locator("[data-gantt-editor-message]")).toContainText("2 pending changes");
    await select(page, "fixed"); await page.keyboard.press("Alt+ArrowRight");
    await expect(page.locator("[data-gantt-editor-message]")).toContainText("Dates unavailable");
    await expect(page.locator('.bar-wrapper[data-id="fixed"] [data-gesture="move"]')).toHaveCount(0);
    await select(page, "milestone"); await page.keyboard.press("Alt+ArrowRight");
    await expect(page.locator("[data-gantt-selection]")).toContainText("2026-09-10 → 2026-09-10");
    await expect(page.locator('.bar-wrapper[data-id="milestone"] [data-gesture="right"]')).toHaveCount(0);
    expect(errors).toEqual([]);
  });
}

test("creation, edits, links, review, and network failure preserve the draft", async ({ page }) => {
  const errors = []; page.on("pageerror", error => errors.push(error.message));
  await setup(page);
  await page.getByRole("button", { name: "Collapse all", exact: true }).click();
  await page.getByRole("button", { name: "New task", exact: true }).click();
  await page.getByLabel("Title", { exact: true }).fill("New graphical task");
  await page.getByRole("combobox", { name: "Parent item", exact: true }).selectOption("package");
  await page.getByRole("button", { name: "Add to draft", exact: true }).click();
  await expect(page.locator("[data-gantt-selection]")).toContainText("New graphical task");
  await expect(page.locator('[data-gantt-row="new:1"]')).toBeVisible();
  await expect(page.locator('.bar-wrapper[data-id="new:1"]')).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("dialog")).toHaveAccessibleName("Edit task");
  await page.getByLabel("Title", { exact: true }).fill("Revised name");
  await page.getByRole("button", { name: "Add to draft", exact: true }).click();
  await select(page, "first"); await page.keyboard.press("l"); await page.keyboard.press("ArrowDown"); await page.keyboard.press("Enter");
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.getByRole("button", { name: "Add to draft", exact: true }).click();
  await expect(page.locator(".gantt-dependency-target")).toHaveCount(1);
  const arrow = page.locator(".gantt-dependency-target");
  await arrow.focus(); await page.keyboard.press("Enter");
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.getByLabel("Lead / lag (working days)", {exact:true}).fill("2");
  await page.getByLabel("Justification of the change/removal").fill("Wait for validation");
  await page.getByRole("button", { name: "Add to draft", exact: true }).click();
  let request;
  await page.route("**/gantt/simulate/", async route => {
    request = route.request().postDataJSON();
    await route.fulfill({ json: { changes: [{ kind: "task", id: "first", title: "Prepare integration", before: { title: "Prepare integration", start: "2026-09-09", end: "2026-09-11", status: "TODO", assignee_name: "Team" }, after: { title: "Prepare integration", start: "2026-09-10", end: "2026-09-15", status: "TODO", assignee_name: "Team" }, indirect: true }], conflicts: [], token: "review-token" } });
  });
  await page.getByRole("button", { name: "Review and apply", exact: true }).click();
  await expect(page.getByRole("dialog")).toContainText("indirect impact");
  expect(request.operations.map(op => op.type)).toEqual(["create", "update", "dependency", "dependency"]);
  await page.route("**/gantt/apply/", route => route.abort("failed"));
  await page.getByRole("button", { name: "Apply all changes" }).click();
  await expect(page.locator("[data-gantt-editor-message]")).toContainText("Draft has been preserved");
  await page.getByRole("button", { name: "Back to draft" }).click();
  await expect(page.getByRole("button", { name: "Undo", exact: true })).toBeEnabled();
  expect(errors).toEqual([]);
});

test("cancel dragging, use field shortcuts, and collapse groups", async ({ page }) => {
  await setup(page);
  await select(page, "first");
  const bar = await page.locator('.bar-wrapper[data-id="first"] [data-gesture="move"]').boundingBox();
  await page.mouse.move(bar.x + bar.width / 2, bar.y + bar.height / 2); await page.mouse.down();
  await page.mouse.move(bar.x + bar.width / 2 + 30, bar.y + bar.height / 2);
  await page.keyboard.press("Escape"); await page.mouse.up();
  await expect(page.locator("[data-gantt-selection]")).toContainText("2026-09-09 → 2026-09-11");
  await page.keyboard.press("Enter");
  await page.getByLabel("Title", { exact: true }).fill("New name");
  await page.getByLabel("Title", { exact: true }).press("n");
  await expect(page.getByRole("dialog")).toHaveCount(1);
  await page.getByRole("button", { name: "Close", exact: true }).click();
  await page.getByRole("button", { name: "Collapse all", exact: true }).click();
  await expect(page.locator('.bar-wrapper[data-id="first"]')).toHaveCount(0);
  await page.getByRole("button", { name: "Expand all", exact: true }).click();
  await expect(page.locator('.bar-wrapper[data-id="first"]')).toBeVisible();
});

test("drag bars and connectors, remove links, and undo", async ({ page }) => {
  const errors = []; page.on("pageerror", error => errors.push(error.message));
  await setup(page);
  await page.locator("[data-gantt-scale]").selectOption("Day");
  await select(page, "first");
  const move = page.locator('.bar-wrapper[data-id="first"] [data-gesture="move"]');
  await move.scrollIntoViewIfNeeded(); let box = await move.boundingBox();
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2); await page.mouse.down();
  await page.mouse.move(box.x + box.width / 2 + 45, box.y + box.height / 2, { steps: 5 }); await page.mouse.up();
  await expect(page.locator("[data-gantt-editor-message]")).toContainText("1 pending change");
  const left = page.locator('.bar-wrapper[data-id="first"] [data-gesture="left"]');
  await left.scrollIntoViewIfNeeded(); box = await left.boundingBox(); await page.mouse.move(box.x + 4, box.y + 10); await page.mouse.down();
  await page.mouse.move(box.x + 49, box.y + 10, { steps: 5 }); await page.mouse.up();
  await expect(page.locator("[data-gantt-editor-message]")).toContainText("2 pending changes");
  const connector = page.locator('.bar-wrapper[data-id="first"] [data-port="F"]');
  await connector.scrollIntoViewIfNeeded(); box = await connector.boundingBox();
  const target = await page.locator('.bar-wrapper[data-id="second"] [data-port="S"]').boundingBox();
  await page.mouse.move(box.x + 5, box.y + 5); await page.mouse.down();
  await page.mouse.move(target.x + target.width / 2, target.y + target.height / 2, { steps: 5 });
  await expect(page.locator(".gantt-link-preview")).toHaveCount(1);
  await page.mouse.up();
  await expect(page.locator(".gantt-link-preview")).toHaveCount(0);
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await page.locator(".gantt-dependency-target").focus(); await page.keyboard.press("Delete");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.locator(".gantt-dependency-target")).toHaveCount(0);
  await expect(page.locator("[data-gantt-editor-message]")).toContainText("2 pending changes");
  await page.getByRole("button", { name: "Undo", exact: true }).click();
  await expect(page.locator(".gantt-dependency-target")).toHaveCount(1);
  expect(errors).toEqual([]);
});

test("integrated Gantt saves a real batch and preserves scale and selection", async ({ page }) => {
  test.setTimeout(120000);
  test.skip(!process.env.GANTT_EDITOR_FIXTURE, "Requires an isolated editor server and database");
  const fixture = JSON.parse(require("node:fs").readFileSync(process.env.GANTT_EDITOR_FIXTURE, "utf8"));
  const baseURL = process.env.ACCEPTANCE_BASE_URL || "http://127.0.0.1:8879";
  await page.context().addCookies([{ name: "sessionid", value: fixture.session, url: baseURL }]);
  const errors = []; page.on("pageerror", error => errors.push(error.message));
  await page.goto(`${baseURL}/manage/portfolio/projects/${fixture.project}/views/gantt/`);
  await page.getByRole("button", { name: "Edit Gantt", exact: true }).click();
  await page.locator("[data-gantt-scale]").selectOption("Month");
  await select(page, fixture.first);
  await page.keyboard.press("Alt+ArrowRight");
  await page.getByRole("button", { name: "New task", exact: true }).click();
  await page.getByLabel("Title", { exact: true }).fill("Task created in Gantt");
  await page.getByRole("button", { name: "Add to draft", exact: true }).click();
  await page.getByRole("button", { name: "Review and apply", exact: true }).click();
  await expect(page.getByRole("dialog")).toContainText("indirect impact");
  await expect(page.getByRole("dialog")).toContainText("Task created in Gantt");
  await Promise.all([
    page.waitForEvent("load"),
    page.getByRole("button", { name: "Apply all changes" }).click(),
  ]);
  await expect(page.getByRole("button", { name: "Edit Gantt", exact: true })).toBeVisible();
  await expect(page.locator("[data-gantt-scale]")).toHaveValue("Month");
  await expect(page.locator("[data-gantt-selection]")).toContainText("Task created in Gantt");
  const state = await page.request.get(`${baseURL}/api/v1/portfolio/projects/${fixture.project}/gantt/data/`);
  expect(state.ok()).toBeTruthy();
  expect((await state.json()).tasks.some(task => task.title === "Task created in Gantt")).toBeTruthy();
  await page.screenshot({ path: test.info().outputPath("gantt-editor-integrated.png"), fullPage: true });
  expect(errors).toEqual([]);
});

async function ctrlBar(page, id) {
  const bar = page.locator(`.bar-wrapper[data-id="${id}"] [data-gesture="move"]`);
  await bar.click({ modifiers: ["Control"] });
}
const port = (page, id, side) => page.locator(`.bar-wrapper[data-id="${id}"] [data-port="${side}"]`);

for (const scale of ["Day", "Week", "Month"]) {
  test(`multiselect and batch editing without dialogs at ${scale}`, async ({ page }) => {
    const errors = []; page.on("pageerror", error => errors.push(error.message));
    await setup(page);
    await page.locator("[data-gantt-scale]").selectOption(scale);
    // Select without the locate button's smooth scroll moving the next target.
    await page.locator('[data-gantt-row="first"] .gantt-editor-title').click();
    await ctrlBar(page, "second");
    await expect(page.locator(".bar-wrapper.is-selected")).toHaveCount(2);
    await expect(page.locator("[data-gantt-selection]")).toContainText("2 selected");
    await ctrlBar(page, "second"); await expect(page.locator(".bar-wrapper.is-selected")).toHaveCount(1);
    await ctrlBar(page, "second");
    await page.keyboard.down("Control");
    await port(page, "first", "F").click();
    await port(page, "fixed", "S").click(); await port(page, "milestone", "S").click();
    await expect(page.locator(".gantt-provisional-links .gantt-dependency-link")).toHaveCount(4);
    await expect(page.locator('[data-gantt-dependency-list="preview"] li')).toHaveCount(4);
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await port(page, "milestone", "S").click();
    await expect(page.locator(".gantt-provisional-links .gantt-dependency-link")).toHaveCount(2);
    await port(page, "milestone", "S").click();
    await page.keyboard.up("Control");
    await expect(page.locator(".gantt-dependency-target")).toHaveCount(4);
    await expect(page.locator(".bar-wrapper.is-selected")).toHaveCount(2);
    await page.keyboard.press("Control+z"); await expect(page.locator(".gantt-dependency-target")).toHaveCount(0);
    await page.keyboard.press("Control+Shift+z"); await expect(page.locator(".gantt-dependency-target")).toHaveCount(4);
    await page.keyboard.down("Control"); await port(page, "first", "S").click(); await port(page, "milestone", "F").click();
    await page.keyboard.press("Escape"); await page.keyboard.up("Control");
    await expect(page.locator(".gantt-dependency-target")).toHaveCount(4);
    await expect(page.locator(".bar-wrapper.is-selected")).toHaveCount(2);
    await page.locator("[data-gantt-scale]").selectOption(scale === "Month" ? "Day" : "Month");
    await expect(page.locator(".bar-wrapper.is-selected")).toHaveCount(2);
    await page.getByRole("button", { name: "Collapse all" }).click();
    await expect(page.locator('.bar-wrapper.is-selected[data-id="first"]')).toHaveCount(0);
    expect(errors).toEqual([]);
  });
}

test("four dependency types, duplicates, and cycles preserve valid targets", async ({ page }) => {
  await setup(page); await select(page, "first");
  for (const from of ["S", "F"]) {
    await page.keyboard.down("Control"); await port(page, "first", from).click();
    await port(page, "second", "S").click(); await port(page, "second", "F").click(); await page.keyboard.up("Control");
  }
  await expect(page.locator(".gantt-dependency-target")).toHaveCount(4);
  for (const type of ["Finish to start", "Start to start", "Finish to finish", "Start to finish"]) await expect(page.locator(`.gantt-dependency-target[aria-label*="· ${type} ·"]`)).toHaveCount(1);
  await expect(page.locator('.gantt-typed-line[aria-label]')).toHaveCount(0);
  const textual = page.locator('[data-gantt-dependency-list="saved"]');
  await textual.locator('summary').click();
  await expect(textual.locator('li')).toHaveCount(4);
  for (const type of ["Finish to start", "Start to start", "Finish to finish", "Start to finish"]) await expect(textual).toContainText(`· ${type} ·`);
  const accessibility = await new AxeBuilder({ page }).include('.project-timeline').withRules(['aria-prohibited-attr']).analyze();
  expect(accessibility.violations).toEqual([]);
  await page.keyboard.down("Control"); await port(page, "first", "F").click();
  await port(page, "first", "S").click(); await port(page, "second", "S").click();
  await expect(page.locator("[data-gantt-editor-message]")).toContainText("2 ignored");
  await page.keyboard.up("Control"); await expect(page.locator(".gantt-dependency-target")).toHaveCount(4);
  await select(page, "second"); await page.keyboard.down("Control"); await port(page, "second", "F").click();
  await port(page, "milestone", "S").click(); await port(page, "first", "S").click();
  await expect(page.locator("[data-gantt-editor-message]")).toContainText("cycle");
  await page.keyboard.up("Control"); await expect(page.locator(".gantt-dependency-target")).toHaveCount(5);
});

test("groups, permissions, external sources, and scrolling during gestures", async ({ page }) => {
  const data = await setup(page);
  data.tasks.find(task => task.id === "fixed").capabilities.dependencies = false;
  data.tasks.find(task => task.id === "milestone").source_managed = true;
  await setup(page, data);
  // Select from the list so the locate button's smooth scroll cannot move the next click target.
  await page.locator('[data-gantt-row="stage"] .gantt-editor-title').click();
  await ctrlBar(page, "first");
  await expect(page.locator(".bar-wrapper.is-selected")).toHaveCount(2);
  await page.keyboard.down("Control"); await port(page, "first", "F").click();
  await expect(page.locator("[data-gantt-editor-message]")).toContainText("Uncheck the parent tasks: Planning");
  await page.keyboard.up("Control");
  await select(page, "first");
  await page.keyboard.down("Control"); await port(page, "first", "F").click();
  await port(page, "second", "S").click();
  const svgHandle = await page.locator("#project-gantt svg").elementHandle();
  const container = page.locator("#project-gantt .gantt-container");
  await container.evaluate(element => { element.scrollLeft += 50; });
  for (const [id, reason] of [["fixed", "Destination refused"], ["milestone", "external origin"]]) {
    const target = port(page, id, "S");
    // A real click first needs the endpoint in view; measure only the gesture itself.
    await target.scrollIntoViewIfNeeded();
    const scroll = await container.evaluate(element => element.scrollLeft);
    await target.click();
    await expect(page.locator("[data-gantt-editor-message]")).toContainText(reason);
    expect(await svgHandle.evaluate(element => element.isConnected)).toBeTruthy();
    expect(await container.evaluate(element => element.scrollLeft)).toBe(scroll);
  }
  await page.keyboard.up("Control");
  await expect(page.locator(".gantt-dependency-target")).toHaveCount(1);
  await select(page, "milestone");
  await page.keyboard.down("Control"); await port(page, "milestone", "F").click();
  await port(page, "second", "S").click(); await page.keyboard.up("Control");
  await expect(page.locator(".gantt-dependency-target")).toHaveCount(2);
});

test("integrated graphical batches save typed relationships and restore multiselection", async ({ page }) => {
  test.setTimeout(120000);
  test.skip(!process.env.GANTT_EDITOR_FIXTURE, "Requires an isolated editor server and database");
  const fixture = JSON.parse(require("node:fs").readFileSync(process.env.GANTT_EDITOR_FIXTURE, "utf8"));
  const baseURL = process.env.ACCEPTANCE_BASE_URL;
  await page.context().addCookies([{ name: "sessionid", value: fixture.session, url: baseURL }]);
  await page.goto(`${baseURL}/manage/portfolio/projects/${fixture.project}/views/gantt/`);
  await page.getByRole("button", { name: "Edit Gantt", exact: true }).click();
  await page.getByRole("button", { name: "New task", exact: true }).click();
  await page.getByLabel("Title", { exact: true }).fill("Target of several sources");
  await page.getByRole("button", { name: "Add to draft", exact: true }).click();
  const destination = await page.locator(".bar-wrapper.is-active").getAttribute("data-id");
  await select(page, fixture.first); await ctrlBar(page, fixture.second);
  await page.keyboard.down("Control"); await port(page, fixture.first, "S").click();
  await port(page, destination, "S").click(); await page.keyboard.up("Control");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.locator("[data-gantt-editor-message]")).toContainText("2 relations added");
  await page.getByRole("button", { name: "Review and apply", exact: true }).click();
  await expect(page.getByRole("dialog")).toContainText("SS");
  await Promise.all([
    page.waitForEvent("load"),
    page.getByRole("button", { name: "Apply all changes" }).click(),
  ]);
  await expect(page.getByRole("button", { name: "Edit Gantt", exact: true })).toBeVisible();
  await expect(page.locator(".bar-wrapper.is-selected")).toHaveCount(2);
  const response = await page.request.get(`${baseURL}/api/v1/portfolio/projects/${fixture.project}/gantt/data/`);
  const state = await response.json();
  const task = state.tasks.find(task => task.title === "Target of several sources");
  const links = state.dependencies.filter(dep => dep.successor === task.id && dep.dependency_type === "SS");
  expect(links).toHaveLength(2);
  await expect(page.locator(".gantt-dependency-target")).toHaveCount(0);
  await page.locator(".project-gantt-legend > summary").click();
  const dependencyList = page.locator('[data-gantt-dependency-list="saved"]');
  await dependencyList.locator("summary").click();
  const textLinks = dependencyList.getByRole("listitem").filter({ hasText: /Target of several sources.*Start to start/ });
  await expect(textLinks).toHaveCount(2);
  await expect(textLinks.first()).toBeVisible();
});

test("rapid Ctrl-clicks do not open panels", async ({ page }) => {
  await setup(page); await select(page, "first");
  await page.keyboard.down("Control");
  await page.locator('.bar-wrapper[data-id="second"] [data-gesture="move"]').dblclick();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await port(page, "first", "F").click();
  await port(page, "second", "S").dblclick();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.locator(".gantt-provisional-links .gantt-dependency-link")).toHaveCount(0);
  await page.keyboard.up("Control");
  await expect(page.locator(".gantt-dependency-target")).toHaveCount(0);
});

test("clicking rejects a target that creates a cycle through another project", async ({ page }) => {
  await setup(page, { dependency_graph: [{ predecessor: "second", successor: "external" }, { predecessor: "external", successor: "first" }] });
  await select(page, "first"); await page.keyboard.down("Control");
  await port(page, "first", "F").click(); await port(page, "milestone", "S").click();
  await port(page, "second", "S").click();
  await expect(page.locator("[data-gantt-editor-message]")).toContainText("cycle");
  await expect(page.locator(".gantt-provisional-links .gantt-dependency-link")).toHaveCount(1);
  await page.keyboard.up("Control");
  await expect(page.locator(".gantt-dependency-target")).toHaveCount(1);
});

for (const mode of ["view", "edit"]) {
  test(`leaf delivery and package encapsulation in ${mode}`, async ({ page }) => {
    await setup(page, { groupFixture: true }, mode === "edit");
    const delivery = page.locator('.bar-wrapper[data-id="stage"]');
    const shadow = page.locator('[data-package-shadow="package"]');
    await expect(delivery.locator('.bar')).toHaveAttribute("height", "5");
    await expect(delivery.locator('.project-delivery-summary')).toHaveCount(1);
    await expect(shadow).toHaveCount(1);
    await expect(page.locator("[data-package-shadow]")).toHaveCount(1);
    for (const theme of ['light', 'dark']) {
      await page.locator('html').evaluate((element, value) => { element.dataset.theme = value; }, theme);
      const matte = theme === 'dark' ? 'rgb(100, 116, 139)' : 'rgb(36, 36, 36)';
      await expect(delivery.locator('.project-delivery-summary')).toHaveCSS('fill', matte);
      const workPackage = page.locator('.bar-wrapper[data-id="package"]');
      await expect(workPackage.locator('.project-package-summary')).toHaveCSS('stroke', matte);
      await expect(shadow).toHaveCSS('fill', matte);
      await page.keyboard.press("Tab");
      await workPackage.focus();
      await expect(workPackage).toBeFocused();
      await expect(workPackage.locator('.project-package-summary')).toHaveCSS('stroke', matte);
      await expect(workPackage).toHaveCSS('outline-style', 'solid');
      if (theme === 'dark') {
        await expect(workPackage.locator('.project-package-outline')).toHaveCSS('display', 'block');
        await expect(workPackage.locator('.project-package-outline')).toHaveCSS('stroke', 'rgb(203, 213, 225)');
      }
      await page.screenshot({ path: test.info().outputPath(`gantt-groups-${mode}-${theme}.png`), fullPage: true });
    }
    await page.locator('html').evaluate(element => { element.dataset.theme = 'light'; });
    const geometry = await shadow.evaluate(element => {
      const box = element.getBBox();
      const bar = document.querySelector('.bar-wrapper[data-id="package"] .bar').getBBox();
      const last = document.querySelector('.bar-wrapper[data-id="subtask"] .bar').getBBox();
      return { x: box.x, width: box.width, bottom: box.y + box.height, barX: bar.x, barWidth: bar.width, lastBottom: last.y + last.height, pointer: getComputedStyle(element.parentNode).pointerEvents };
    });
    expect(geometry.x).toBe(geometry.barX);
    expect(geometry.width).toBe(geometry.barWidth);
    expect(geometry.bottom).toBeGreaterThan(geometry.lastBottom);
    expect(geometry.pointer).toBe("none");
    await page.locator("svg.gantt").evaluate(svg => svg.setCurrentTime(1));
    await expect(delivery.locator(".project-delivery-label")).toBeVisible();
    await expect.poll(() => delivery.evaluate(wrapper => {
      const label = wrapper.querySelector(".project-delivery-label").getBBox();
      const bar = wrapper.querySelector(".bar").getBBox();
      return label.y + label.height <= bar.y;
    })).toBe(true);
    await page.screenshot({ path: test.info().outputPath(`gantt-groups-${mode}.png`), fullPage: true });
    await page.locator('[data-gantt-row="package"] button').first().click();
    await expect(shadow).toHaveCount(0);
    await page.locator('[data-gantt-row="package"] button').first().click();
    await expect(shadow).toHaveCount(1);
    await page.locator('[data-gantt-scale]').selectOption("Month");
    await expect(shadow).toHaveCount(1);
    await expect(delivery.locator('.bar')).toHaveAttribute("height", "5");
    await expect(page.locator('.project-package-shadows')).toHaveCount(1);
  });
}


test("columns preserve draft selection and show undo/redo dates", async ({ page }) => {
  await setup(page);
  await select(page, "first");
  await page.keyboard.press("Alt+ArrowRight");
  const pending = await page.locator("[data-gantt-editor-message]").textContent();
  await page.locator(".gantt-columns-menu summary").click();
  await page.locator('[data-gantt-column="start"]').check();
  const cell = page.locator('[data-gantt-row="first"] [data-gantt-column-cell="start"]');
  const moved = await cell.textContent();
  await expect(page.locator('[data-gantt-row="first"]')).toHaveClass(/is-selected/);
  await expect(page.locator("[data-gantt-editor-message]")).toHaveText(pending);
  await page.keyboard.press("Escape");
  await page.locator("[data-gantt-undo]").click();
  await expect(cell).not.toHaveText(moved);
  await page.locator("[data-gantt-redo]").click();
  await expect(cell).toHaveText(moved);
});

test("all columns keep chart rows aligned in dark mode and after collapse", async ({ page }) => {
  await setup(page);
  await page.evaluate(() => document.documentElement.dataset.theme = 'dark');
  await page.locator('.gantt-columns-menu summary').click();
  for (const id of ['start', 'end', 'assignee', 'status', 'type']) await page.locator(`[data-gantt-column="${id}"]`).check();
  await page.keyboard.press('Escape');
  const row = await page.locator('[data-gantt-row="first"]').boundingBox();
  const bar = await page.locator('.bar-wrapper[data-id="first"] .bar').boundingBox();
  expect(Math.abs(row.y + row.height / 2 - bar.y - bar.height / 2)).toBeLessThan(2);
  const list = page.locator('[data-gantt-list]');
  await list.evaluate(el => { el.scrollLeft = 100; });
  await page.locator('.gantt-columns-menu summary').click();
  await page.locator('[data-gantt-column="progress"]').uncheck();
  expect(await list.evaluate(el => el.scrollLeft)).toBe(100);
  await page.keyboard.press('Escape');
  await page.locator('[data-hierarchy-all="collapse"]').click();
  await expect(page.locator('[data-gantt-row]')).toHaveCount(1);
  await page.locator('[data-hierarchy-all="expand"]').click();
  await expect(page.locator('[data-gantt-row="first"] [data-gantt-column-cell]')).toHaveCount(5);
  await page.screenshot({path:'/tmp/govtic-gantt-columns-dark.png'});
});

for (const theme of ['light', 'dark']) test(`zoom preserves scale, rows and editing at ${theme} theme`, async ({ page }) => {
  await setup(page, {}, false);
  await page.evaluate(theme => document.documentElement.dataset.theme = theme, theme);
  const width = () => page.locator('#project-gantt .gantt-container').evaluate(el => parseFloat(el.style.getPropertyValue('--gv-column-width')));
  const zoomIn = page.locator('[data-gantt-zoom="0.25"]');
  const zoomOut = page.locator('[data-gantt-zoom="-0.25"]');
  const reset = page.locator('[data-gantt-zoom="0"]');
  expect(await width()).toBe(140);
  await zoomIn.click();
  expect(await width()).toBe(175);
  await expect(reset).toHaveText('125%');
  await page.locator('[data-gantt-scale]').selectOption('Month');
  expect(await width()).toBe(150);
  await page.getByRole('button', { name: 'Edit Gantt', exact: true }).click();
  expect(await width()).toBe(150);
  await zoomIn.click();
  expect(await width()).toBe(180);
  await expect(page.locator('[data-gantt-review]')).toBeDisabled();
  await expect(page.locator('.gantt-move-target').first()).toBeVisible();
  await reset.click();
  expect(await width()).toBe(120);
  await zoomOut.click(); await zoomOut.click();
  await expect(zoomOut).toBeDisabled();
  expect(await width()).toBe(60);
  for (let i = 0; i < 6; i++) await zoomIn.click();
  await expect(zoomIn).toBeDisabled();
  expect(await width()).toBe(240);
  await reset.focus(); await page.keyboard.press('Enter');
  expect(await width()).toBe(120);
  await expect(page.locator('#project-gantt .tick.thick').first()).toHaveCSS('stroke-width', '1.2px');
  for (const width of [390, 320]) {
    await page.setViewportSize({width, height: 844});
    const panel = page.locator('[data-gantt-zoom-controls]');
    await expect(panel).toBeInViewport({ratio: 1});
    expect((await panel.boundingBox()).height).toBeGreaterThan(0);
    await expect(zoomIn).toBeInViewport({ratio: 1});
    await expect(zoomOut).toBeInViewport({ratio: 1});
  }
  await page.screenshot({path: test.info().outputPath(`gantt-zoom-${theme}.png`)});
});

test("status-only edits preserve an unassigned task and its existing weekend dates", async ({ page }) => {
  await setup(page, {custom_fields: [{key:"added_later", label:"Required later", type:"TEXT", options:[], required:true}], tasks: [{id: "first", title: "Queued task", type: "ACTIVITY", parent: null,
    start: "2026-09-12", end: "2026-09-13", status: "TODO", assignee: null, dependencies: [], scheduling_mode:"MANUAL", working_duration:null, earliest_start:null, deadline:null,
    capabilities: {manage: true, execute: true, assign: true, transitions: [{target_status: "WAITING", label: "Waiting", allowed: true, reason_required: false}]}}]});
  await select(page, "first");
  await page.keyboard.press("Enter");
  await expect(page.getByRole("combobox", {name: "Owner", exact: true})).toHaveValue("");
  await page.getByRole("combobox", {name: "Change status", exact: true}).selectOption("WAITING");
  await page.getByRole("button", {name: "Add to draft", exact: true}).click();
  await expect(page.getByRole("dialog")).not.toBeVisible();
  let operations;
  await page.route("**/gantt/simulate/", async route => {
    operations = route.request().postDataJSON().operations;
    await route.fulfill({json: {changes: [], conflicts: [], token: "review"}});
  });
  await page.getByRole("button", {name: "Review and apply", exact: true}).click();
  expect(operations).toEqual([{type: "transition", ref: "first", target_status: "WAITING", justification: ""}]);
});

test("scheduling mode and duration are explicit draft edits", async ({ page }) => {
  await setup(page);
  await select(page, "first");
  await page.keyboard.press("Enter");
  await page.locator('select[name="scheduling_mode"]').selectOption("AUTO");
  await page.locator('input[name="working_duration"]').fill("3");
  await page.locator('input[name="deadline"]').fill("2026-09-30");
  await page.getByRole("button", {name: "Add to draft", exact:true}).click();
  let operations;
  await page.route("**/gantt/simulate/", async route => {
    operations = route.request().postDataJSON().operations;
    await route.fulfill({json:{changes:[], warnings:[], conflicts:[], token:"review"}});
  });
  await page.getByRole("button", {name:"Review and apply",exact:true}).click();
  expect(operations).toEqual([{type:"scheduling",ref:"first",scheduling_mode:"AUTO",working_duration:3,deadline:"2026-09-30"}]);
});

test("Agile Gantt creates an unassigned task without a parent", async ({ page }) => {
  await setup(page, {approach: "SCRUM", default_scheduling_mode: "MANUAL", tasks: []});
  await page.locator("[data-gantt-new]").click();
  await page.locator('input[name="title"]').fill("Independent Agile task");
  await page.locator('select[name="assignee"]').selectOption("");
  await expect(page.locator('select[name="parent"]')).toHaveValue("");
  await expect(page.locator('select[name="parent"]')).not.toHaveAttribute("required");
  await page.getByRole("button", {name: "Add to draft", exact: true}).click();
  await expect(page.getByRole("dialog")).not.toBeVisible();
  let operations;
  await page.route("**/gantt/simulate/", async route => {
    operations = route.request().postDataJSON().operations;
    await route.fulfill({json: {changes: [], conflicts: [], token: "review"}});
  });
  await page.getByRole("button", {name: "Review and apply", exact: true}).click();
  await expect(page.getByRole("dialog")).toBeVisible();
  expect(operations).toHaveLength(1);
  expect(operations[0]).toMatchObject({type: "create", parent: null, assignee: null, scheduling_mode: "MANUAL"});
});

test("custom fields are required on creation and survive draft edits and review", async ({ page }) => {
  await setup(page, { custom_fields: [
    {key: "severity", label: "Severity", type: "CHOICE", options: ["Low", "High"], required: true},
    {key: "points", label: "Points", type: "NUMBER", options: [], required: false},
    {key: "day", label: "Target day", type: "DATE", options: [], required: false},
    {key: "tags", label: "Labels", type: "LABELS", options: [], required: false},
  ] });
  await page.locator("[data-gantt-new]").click();
  await page.getByLabel("Title", {exact:true}).fill("Custom task");
  await page.getByRole("combobox", {name:"Parent item", exact:true}).selectOption("stage");
  await page.getByRole("button", {name:"Add to draft", exact:true}).click();
  await expect(page.getByRole("dialog")).toBeVisible();
  await expect(page.getByRole("combobox", {name:"Severity", exact:true})).toBeFocused();
  await page.getByRole("combobox", {name:"Severity", exact:true}).selectOption("High");
  await page.getByLabel("Points", {exact:true}).fill("2.5");
  await page.getByLabel("Target day", {exact:true}).fill("2026-09-30");
  await page.getByLabel("Labels", {exact:true}).fill("ui,api");
  await page.getByRole("button", {name:"Add to draft", exact:true}).click();
  await select(page, "new:1");
  await page.keyboard.press("Enter");
  await expect(page.getByRole("combobox", {name:"Severity", exact:true})).toHaveValue("High");
  await expect(page.getByLabel("Points", {exact:true})).toHaveValue("2.5");
  await page.getByRole("combobox", {name:"Severity", exact:true}).selectOption("Low");
  await page.getByRole("button", {name:"Add to draft", exact:true}).click();
  let operations;
  await page.route("**/gantt/simulate/", async route => {
    operations = route.request().postDataJSON().operations;
    await route.fulfill({json: {changes: [{kind:"task", id:"new:1", title:"Custom task", before:null, after:{title:"Custom task", custom_values:operations.at(-1).custom_values}}], conflicts:[], token:"review"}});
  });
  await page.getByRole("button", {name:"Review and apply", exact:true}).click();
  await expect(page.getByRole("dialog")).toContainText("Severity: Low");
  expect(operations[0].custom_values).toEqual({severity:"High", points:"2.5", day:"2026-09-30", tags:"ui,api"});
  expect(operations[1]).toMatchObject({type:"update", ref:"new:1", custom_values:{severity:"Low"}});
});

test('recalculation confirms an unchanged schedule without pending edits or an empty review', async ({page}) => {
  await setup(page);
  await page.evaluate(() => {
    const warning=document.createElement('span');warning.dataset.scheduleRecalculationWarning='';warning.textContent='Schedule needs recalculation';document.body.prepend(warning);
  });
  const requests=[];let finish;
  await page.route('**/gantt/simulate/', route => new Promise(resolve => {
    requests.push(route.request().postDataJSON());
    finish=async()=>{await route.fulfill({json:{changes:[],conflicts:[],warnings:[],token:'empty-review',version:'current-version'}});resolve()};
  }));
  const recalculate=page.getByRole('button',{name:'Recalculate schedule',exact:true});
  await recalculate.click();
  await expect(recalculate).toBeDisabled();
  await expect(page.locator('[data-gantt-editor-message]')).toHaveText('Recalculating schedule...');
  await expect.poll(()=>requests.length).toBe(1);
  await recalculate.evaluate(button=>button.click());expect(requests).toHaveLength(1);
  await finish();
  await expect(page.locator('[data-gantt-editor-message]')).toHaveText('The schedule is already up to date. No items need to change.');
  await expect(page.locator('[data-gantt-review]')).toBeDisabled();
  await expect(page.locator('[data-gantt-undo]')).toBeDisabled();
  await expect(page.locator('[data-gantt-redo]')).toBeDisabled();
  await expect(page.locator('.project-timeline')).toHaveAttribute('data-gantt-pending','false');
  await expect(page.locator('[data-schedule-recalculation-warning]')).toHaveCount(0);
  await expect(page.getByRole('dialog')).not.toBeVisible();
  await recalculate.click();await expect.poll(()=>requests.length).toBe(2);await finish();
  await expect(recalculate).toBeEnabled();
  expect(requests[1].version).toBe('current-version');
  expect(requests[1].operations).toEqual([{type:'recalculate',ref:'test'}]);
});

test('recalculation counts affected items and keeps application behind review', async ({page}) => {
  const data=await setup(page);let applications=0;
  const changes=data.tasks.filter(task=>['first','second'].includes(task.id)).map(task=>({kind:'task',id:task.id,title:task.title,before:task,after:{...task,start:'2026-09-10',end:'2026-09-15'},indirect:true}));
  await page.route('**/gantt/simulate/',route=>route.fulfill({json:{changes,conflicts:[],warnings:[],token:'review-token'}}));
  await page.route('**/gantt/apply/',route=>{applications++;return route.abort()});
  await page.getByRole('button',{name:'Recalculate schedule',exact:true}).click();
  await expect(page.locator('[data-gantt-editor-message]')).toHaveText('2 items would change. Review before applying.');
  expect(applications).toBe(0);
  await page.locator('[data-gantt-review]').click();
  await expect(page.getByRole('dialog')).toContainText('2 affected items.');
  await expect(page.getByRole('dialog').locator('tbody tr')).toHaveCount(2);
  await expect(page.getByRole('button',{name:'Apply all changes',exact:true})).toBeVisible();
  expect(applications).toBe(0);
});

test('review of a draft with no net changes offers no apply action', async ({page}) => {
  await setup(page);await select(page,'first');await page.keyboard.press('Enter');
  await page.getByLabel('Title',{exact:true}).fill('Draft title');await page.getByRole('button',{name:'Add to draft',exact:true}).click();
  await page.route('**/gantt/simulate/',route=>route.fulfill({json:{changes:[],conflicts:[],token:'empty-review'}}));
  await page.locator('[data-gantt-review]').click();
  await expect(page.getByRole('dialog')).toContainText('The draft does not change any items. There is nothing to apply.');
  await expect(page.getByRole('dialog').locator('table')).toHaveCount(0);
  await expect(page.getByRole('button',{name:'Apply all changes',exact:true})).toHaveCount(0);
  await page.getByRole('button',{name:'Back to draft',exact:true}).click();
  await expect(page.locator('[data-gantt-undo]')).toBeEnabled();
});

for(const failure of ['network','conflict']) test(`recalculation preserves existing draft after ${failure}`,async({page})=>{
  await setup(page);await select(page,'first');await page.keyboard.press('Enter');
  await page.getByLabel('Title',{exact:true}).fill('Draft title');await page.getByRole('button',{name:'Add to draft',exact:true}).click();
  const requests=[];
  await page.route('**/gantt/simulate/',route=>{
    requests.push(route.request().postDataJSON());
    return failure==='network'?route.abort():route.fulfill({json:{changes:[],conflicts:['Calendar conflict'],token:null}});
  });
  const recalculate=page.getByRole('button',{name:'Recalculate schedule',exact:true});await recalculate.click();
  await expect(page.locator('[data-gantt-editor-message]')).toContainText(failure==='network'?'Unable to complete the request':'Calendar conflict');
  await expect(recalculate).toBeEnabled();await expect(page.locator('[data-gantt-review]')).toBeEnabled();
  await recalculate.click();await expect(recalculate).toBeEnabled();
  expect(requests[1].operations.map(op=>op.type)).toEqual(['update','recalculate']);
  await expect(page.locator('[data-gantt-row="first"]')).toContainText('Draft title');
});
