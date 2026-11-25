const fs = require("node:fs");
const { test, expect } = require("@playwright/test");
const { loadActionUI, loadTranslations, submitAndWait, submitProjectCard } = require("./helpers");

test.beforeEach(async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await loadTranslations(page);
});

// An isolated project database/session is created by project-workspace.seed.py.
test("hybrid project covers Gantt, dependencies, Kanban, and schedule simulation", async ({ page }) => {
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
  await page.getByRole("button", { name: "Locate in schedule: Prepare integration", exact: true }).click();
  await expect(page.locator("[data-gantt-selection]")).toContainText("Prepare integration");
  await expect(page.locator("[data-gantt-selection]")).toContainText("Priority normal");
  await expect(page.locator("details.panel > summary:visible").filter({ hasText: /^Dependencies \(1\)$/ })).toBeVisible();
  await page.locator("[data-gantt-scale]").selectOption("Month");
  await expect(page.locator("#project-gantt svg.gantt")).toBeVisible();
  await expect(page.locator("[data-gantt-selection]")).toContainText("Prepare integration");
  await page.locator("[data-gantt-scale]").selectOption("Day");
  await page.getByRole("button", { name: "Today", exact: true }).click();
  await page.getByRole("group", { name: "More schedule actions" }).getByRole("button", { name: "More actions", exact: true }).click();
  await page.getByRole("button", { name: "Start", exact: true }).click();
  await page.goto(`${projectURL}/views/kanban/`);
  await page.getByLabel("Search", { exact: true }).fill("Validate integration");
  await page.getByLabel("Search", { exact: true }).press("Enter");
  await page.waitForURL(/[?&]q=Validate/);
  await expect(page.locator("[data-task]")).toHaveCount(1);
  await page.getByRole("link", { name: "Scope and tasks", exact: true }).click();
  await expect(page.getByLabel("Search", { exact: true })).toHaveValue("Validate integration");
  await expect(page.getByRole("link", { name: "Prepare integration", exact: true })).toHaveCount(0);
  await page.goto(`${projectURL}/views/kanban/`);
  const blocked = page.locator(`[data-task="${fixture.b}"]`);
  await expect(blocked.locator("[data-dependency-trigger]")).toBeVisible();
  await blocked.locator("summary").click();
  await expect(blocked.locator('select[name=target_status] option[value=IN_PROGRESS]')).toBeDisabled();
  await expect(blocked.locator('select[name=target_status] option[value=IN_PROGRESS]')).toContainText("Pending dependency");
  const independent = page.locator(`[data-task="${fixture.c}"]`);
  const moveForm = independent.locator("form.project-card-form");
  await page.getByLabel("Compact cards").check();
  await expect(page.locator("[data-project-board]")).toHaveClass(/is-compact/);
  await page.getByLabel("Compact cards").uncheck();
  await independent.locator("summary").focus();
  await page.keyboard.press("Enter");
  await independent.locator("select[name=target_status]").selectOption("IN_PROGRESS");
  await independent.locator("[data-action-submit]").focus();
  await submitProjectCard(moveForm, () => page.keyboard.press("Enter"));
  await expect(page.locator(`[data-status=IN_PROGRESS] [data-task="${fixture.c}"]`)).toBeVisible({ timeout: 30000 });
  await expect(page.locator('[data-board-announcement][role=status]')).toHaveText(/moved to In progress\./i);
  const handle = page.locator(`[data-task="${fixture.c}"] [data-card-handle]`);
  await handle.dragTo(page.locator("[data-status=BLOCKED] .project-column-cards"), { targetPosition: { x: 24, y: 24 } });
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).not.toBeVisible();
  await expect(page.locator(`[data-status=IN_PROGRESS] [data-task="${fixture.c}"]`)).toBeVisible({ timeout: 30000 });
  await handle.dragTo(page.locator("[data-status=WAITING] .project-column-cards"), { targetPosition: { x: 24, y: 24 } });
  await page.getByLabel("Reason for moving").fill("Blocker found during acceptance testing");
  await submitProjectCard(moveForm, () => page.getByRole("button", { name: "Confirm move" }).click());
  await expect(page.locator(`[data-status=WAITING] [data-task="${fixture.c}"]`)).toBeVisible({ timeout: 30000 });
  await expect(page.locator('[data-board-announcement][role=status]')).toHaveText(/moved to Waiting\./i);
  await page.goto(`${projectURL}/schedule/`);
  await page.getByLabel(/^Task\b/).selectOption(fixture.a);
  const start = new Date(`${fixture.start}T12:00:00Z`);
  start.setUTCDate(start.getUTCDate() + 2);
  const end = new Date(start); end.setUTCDate(end.getUTCDate() + 1);
  await page.getByLabel(/^New start(?! of project)/).fill(start.toISOString().slice(0, 10));
  await page.getByLabel(/^New end/).fill(end.toISOString().slice(0, 10));
  await submitAndWait(page, page.getByRole("button", { name: "Simulate", exact: true }));
  await expect(page.getByRole("heading", { name: "Proposed impact" })).toBeVisible();
  await expect(page.getByRole("cell", { name: "Validate integration", exact: true })).toBeVisible();
  page.once("dialog", dialog => dialog.accept());
  await submitAndWait(page, page.getByRole("button", { name: "Apply schedule" }));
  await expect(page.locator("#project-gantt svg.gantt")).toBeVisible();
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
  await expect(page.getByRole("button", { name: "Locate in schedule: Plan next delivery", exact: true })).toBeVisible();
  expect(await page.evaluate(() => window.ganttXss)).toBeUndefined();
  await expect(page.locator("#project-gantt image, #project-gantt img")).toHaveCount(0);
  await page.getByLabel("Search", { exact: true }).fill("nonexistent task");
  await page.getByLabel("Search", { exact: true }).press("Enter");
  await page.waitForURL(/[?&]q=nonexistent/);
  await expect(page.getByRole("heading", { name: "No scheduled item" })).toBeVisible();
  await expect(page.locator("[data-gantt-scale]")).toBeDisabled();
  for (const tab of ["kanban", "gantt"]) {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`${projectURL}/${tab}/`);
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    if (tab === "kanban") {
      const card = page.locator(`[data-task="${fixture.c}"]`);
      await card.locator("summary").click();
      await expect(card.locator("select[name=target_status]")).toBeVisible();
    } else {
      await page.getByRole("button", { name: "Locate in schedule: Prepare integration", exact: true }).click();
      await expect(page.locator("[data-gantt-selection]")).toContainText("Prepare integration");
    }
  }
  expect(errors).toEqual([]);
});

test("collapsing hierarchy keeps groups, selection, and bars synchronized", async ({ page }) => {
  const tasks = [
    { id: "stage", name: "Planning", group: true, type: "PACKAGE", ancestors: "" },
    { id: "activity", name: "Requirements", group: true, type: "ACTIVITY", ancestors: "stage" },
    { id: "child", name: "Interviews", group: false, type: "ACTIVITY", ancestors: "activity stage" },
    { id: "milestone", name: "Approval", group: false, type: "MILESTONE", ancestors: "" },
  ].map(task => ({ ...task, start: "2026-09-09", end: "2026-09-09", progress: 0,
    status_label: "To do", assignee_name: "Team", priority_label: "Normal", url: "#",
    custom_class: "project-status-todo", dependencies: task.id === "milestone" ? ["child"] : [],
  }));
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.setContent(`<div class="project-timeline"><div data-hierarchy-controls><button data-hierarchy-all="expand">Expand all</button><button data-hierarchy-all="collapse">Collapse all</button></div>
    <select data-gantt-scale><option>Week</option><option>Month</option></select><button data-gantt-start>Start</button><button data-gantt-today>Today</button><div data-gantt-zoom-controls hidden></div>
    <div class="project-gantt-layout"><div class="project-gantt-list" data-gantt-list><div class="project-gantt-list-heading">Tasks</div>${tasks.map(task => `<div class="project-gantt-row" data-gantt-row="${task.id}" data-hierarchy-row="${task.id}" data-ancestors="${task.ancestors}"><button data-hierarchy-toggle="${task.id}" data-title="${task.name}" aria-expanded="true"><span>▾</span></button>${task.name}<button data-gantt-locate="${task.id}">Locate</button></div>`).join("")}</div><div id="project-gantt"></div></div>
    <div data-gantt-selection></div><script type="application/json" id="project-gantt-data">${JSON.stringify(tasks)}</script><script type="application/json" id="project-calendar-data">[]</script></div>`);
  await page.addStyleTag({ path: "static/vendor/frappe-gantt.css" });
  await page.addStyleTag({ path: "static/css/project-workspace.css" });
  await loadActionUI(page);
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
  await expect(page.locator("[data-gantt-selection]")).toContainText("Requirements");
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
    <div class="content-heading"><h1>Test project</h1></div>
    <nav class="ui-tabs ui-tabs-line mb-6">Kanban</nav>
    <form class="filter-toolbar mb-4"><input placeholder="Search"></form>
    <div class="project-summary">30 tasks</div>
    <section class="project-board-view" data-project-viewport>
      <div class="project-view-toolbar"><h2>Task board</h2><button data-project-expand aria-label="Expand board" hidden><span data-action-label>Expand board</span></button><span data-project-expand-message></span></div>
      <div class="project-board" data-project-board>${["To do", "Done"].map(label => `<section class="project-column project-status-todo"><header class="project-column-heading"><h3>${label}</h3></header><div class="project-column-cards" tabindex="0">${Array.from({ length: 15 }, (_, index) => `<article class="project-card"><h4>Task ${index}</h4><p>Task description</p></article>`).join("")}</div></section>`).join("")}</div>
    </section></main>`);
  for (const path of ["static/css/igovmanager.css", "static/css/project-workspace.css"]) await page.addStyleTag({ path });
  await loadActionUI(page);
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
  await page.getByRole("button", { name: "Expand board" }).click();
  await expect(viewport).toHaveAttribute("data-project-view-mode", "workspace");
  await expect(viewport).toHaveAttribute("data-project-view-mode", "workspace");
  await page.getByRole("button", { name: "Collapse" }).click();
  await expect(page.getByRole("button", { name: "Expand board" })).toBeFocused();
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
  await page.getByRole("button", { name: "Edit Gantt", exact: true }).click();
  await expect(page.locator(".bar-wrapper")).toHaveCount(1);
  await expect(page.locator(".project-work-package")).toHaveCount(1);
  await expect(page.locator(".project-delivery-summary, [data-package-shadow]")).toHaveCount(0);
});

test("MS Project imports show validation errors and accept a valid schedule", async ({ page }, testInfo) => {
  test.skip(!process.env.PROJECT_WORKSPACE_FIXTURE, "Requires a project fixture in an isolated database");
  const fixture = JSON.parse(fs.readFileSync(process.env.PROJECT_WORKSPACE_FIXTURE, "utf8"));
  await page.context().addCookies([
    { name: "sessionid", value: fixture.session, url: process.env.ACCEPTANCE_BASE_URL },
  ]);
  const projectURL = `/manage/portfolio/projects/${fixture.project}`;
  await page.goto(`${projectURL}/views/gantt/?q=`);
  const before = await page.locator("[data-gantt-row]").count();
  expect(before).toBeGreaterThan(0);
  const cases = [
    ["<Task><UID>1</UID><Name>Invalid numeric</Name><PercentComplete>INF</PercentComplete></Task>", "Invalid numeric has invalid values"],
    ["<Task><UID>1</UID><Name>First task</Name></Task><Task><UID>1</UID><Name>Second task</Name></Task>", "missing or duplicate UID"],
  ];
  for (const [tasks, message] of cases) {
    await page.goto(`${projectURL}/msproject/import/`);
    await page.locator("#id_file").setInputFiles({
      name: "invalid.xml", mimeType: "application/xml",
      buffer: Buffer.from(`<Project xmlns="http://schemas.microsoft.com/project"><Tasks>${tasks}</Tasks></Project>`),
    });
    await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
    await expect(page.getByRole("main")).toContainText(message);
    await expect(page).toHaveURL(url => url.pathname === `${projectURL}/msproject/import/`);
    await page.screenshot({ path: testInfo.outputPath(`msproject-${message.startsWith("missing") ? "uid" : "numeric"}-validation.png`), fullPage: true });
    await page.goto(`${projectURL}/views/gantt/?q=`);
    await expect(page.locator("[data-gantt-row]")).toHaveCount(before);
  }
  const download = await page.request.get(`${projectURL}/msproject/export/`);
  expect(download.ok()).toBeTruthy();
  expect(await download.text()).toContain("<Code>govtic:");
  await page.goto(`${projectURL}/msproject/import/`);
  await page.locator("#id_file").setInputFiles({
    name: "valid.xml", mimeType: "application/xml",
    buffer: Buffer.from('<Project xmlns="http://schemas.microsoft.com/project"><Tasks><Task><UID>1</UID><Name>Valid import</Name></Task></Tasks></Project>'),
  });
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page).toHaveURL(url => url.pathname === `${projectURL}/views/gantt/`);
  await page.goto(`${projectURL}/views/gantt/?q=`);
  await expect(page.locator("[data-gantt-row]")).toHaveCount(before + 2);
});
