const { expect, test } = require("@playwright/test");

const { submitAndWait, login, setLanguage, paginatedResults, resetSession, reveal } = require("./helpers");

async function loginInEnglish(page, username) {
  await login(page, username);
  if ((await page.locator("html").getAttribute("lang")) === "en") return;
  await setLanguage(page, "en");
  await expect(page.locator("html")).toHaveAttribute("lang", "en");
}

test("projects and tasks integrate navigation, filters, and work queues", async ({
  page,
}) => {
  await loginInEnglish(page, "operator.local");

  let response = await page.goto("/manage/tasks/");
  expect(response.status()).toBe(200);
  await expect(page.getByRole("heading", { name: "Tasks", exact: true })).toBeVisible();
  const tabs = page.getByRole("navigation", { name: "Task inboxes" });
  for (const name of [
    "Mine",
    "Task pools",
    "Following",
    "Managed by me",
    "Operation",
  ]) {
    await expect(tabs.getByRole("link", { name, exact: true })).toBeVisible();
  }
  await expect(page.getByRole("form", { name: "Filter tasks" })).toBeVisible();
  await tabs.getByRole("link", { name: "Operation", exact: true }).click();
  await expect(tabs.getByRole("link", { name: "Operation", exact: true })).toHaveClass(
    /active/,
  );

  response = await page.goto("/manage/portfolio/projects/");
  expect(response.status()).toBe(200);
  await expect(page.getByRole("heading", { name: "Projects", exact: true })).toBeVisible();
  await expect(page.getByRole("form", { name: "Filter projects" })).toBeVisible();

  response = await page.goto("/manage/pendencias/");
  expect(response.status()).toBe(404);
});

test("project workflow covers tasks, blockers, checklists, and closure in the browser", async ({ page }) => {
  // Four real sessions take the same project from planning through task completion and closure.
  test.setTimeout(240000);
  const suffix = Date.now().toString(36);
  const projectTitle = `Integrated delivery ${suffix}`;
  const taskTitle = `Validate delivery ${suffix}`;
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("dialog", dialog => dialog.accept());
  const nextAction = page.getByRole("region", { name: "Next action", exact: true });
  const completion = nextAction.getByRole("button", { name: "Confirm completion", exact: true });
  await loginInEnglish(page, "operator.local");
  const actionsResponse = await page.request.get("/api/v1/management/planning/actions/");
  expect(actionsResponse.status()).toBe(200);
  const action = paginatedResults(await actionsResponse.json()).find(item => item.code === "ACE-ACAO-01");
  expect(action).toBeTruthy();
  // People run projects: technical accounts such as operator.local are not offered as manager or assignee.
  await resetSession(page);
  await loginInEnglish(page, "marta.projetos");
  await page.goto("/manage/portfolio/projects/create/");
  await page.getByLabel(/Code/).fill(`REV-${suffix}`);
  await page.getByLabel(/Title/).fill(projectTitle);
  await page.getByLabel(/Description/).fill("Delivery with verified acceptance.");
  await (await reveal(page.locator("#id_manager"))).selectOption({ label: "Marta Projetos (marta.projetos)" });
  await (await reveal(page.locator("#id_unit"))).selectOption({ label: "TIC — Information and Communication Technology" });
  const service = page.locator('[data-catalog-kind="services"]').filter({ hasText: "Citizen Service Portal" });
  await (await reveal(service)).locator('[data-item-only]').check();
  await (await reveal(page.locator("#id_planned_start"))).fill(action.planned_start);
  await (await reveal(page.locator("#id_planned_end"))).fill(action.planned_end);
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page.getByRole("heading", { level: 1 })).toContainText(projectTitle);
  const projectUrl = new URL(page.url()).pathname;
  const projectId = projectUrl.split("/").filter(Boolean).at(-1);
  await page.goto(`${projectUrl}edit/`);
  const planningIssues = page.locator("#project-activation-issues");
  // The project manager cannot link plan actions: the issue names whom to ask instead of a Fix link.
  await expect(planningIssues).toContainText("A planning manager can link this project");
  await expect(planningIssues).toContainText("Ask: Bruno Governanca");
  await expect(planningIssues.getByRole("link", { name: "Fix", exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Start project", exact: true })).toBeDisabled();
  await resetSession(page);
  await loginInEnglish(page, "bruno.governanca");
  const linkResponse = await page.goto(`/manage/management/planning/actions/${action.id}/projects/`);
  expect(linkResponse.status()).toBe(200);
  await page.locator('select[name="project"]').selectOption(projectId);
  await submitAndWait(page, page.getByRole("button", { name: "Link project", exact: true }));
  await expect(page.getByRole("link", { name: new RegExp(projectTitle) })).toBeVisible();
  await resetSession(page);
  await loginInEnglish(page, "marta.projetos");
  await page.goto(`${projectUrl}edit/`);
  const checklistRule = page.locator('[data-task-workflow] [name="require_checklist"]');
  await expect(checklistRule).toBeChecked();
  await expect(checklistRule).toBeDisabled();
  await page.locator('[data-workflow-restore]').click();
  await expect(checklistRule).toBeChecked();
  await submitAndWait(page, page.locator('[data-task-workflow] button[type="submit"]'));
  await submitAndWait(page, page.locator('form[action*="/activate/"] button'));
  await page.goto(`${projectUrl}views/work/`);
  await page.goto(await page.locator("[data-task-create]").getAttribute("href"));
  await page.getByLabel(/Title/).fill(taskTitle);
  await (await reveal(page.locator("#id_assignee"))).selectOption({ label: "Marta Projetos (marta.projetos)" });
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(taskTitle);
  const taskUrl = page.url();
  await page.locator('form[action*="/checklist/add/"] input[name="title"]').fill("Check the result");
  await submitAndWait(page, page.locator('form[action*="/checklist/add/"] button'));
  await expect(nextAction.getByRole("link", { name: "Complete 1 pending checklist item before finishing." })).toBeVisible();
  await expect(nextAction.locator('form[action*="/transition/done/"]')).toHaveCount(0);
  await page.goto(`${projectUrl}edit/`);
  // Open tasks are listed as blockers and keep the conclusion disabled.
  await expect(page.locator("#project-close-issues")).toContainText(`Close the task: ${taskTitle}`);
  await expect(page.locator('form[action*="/complete/"] button')).toBeDisabled();
  await page.goto(taskUrl);
  await submitAndWait(page, nextAction.getByRole("button", { name: "Start work", exact: true }));
  await page.getByRole("button", { name: "More actions", exact: true }).click();
  await page.getByRole("button", { name: "Change status", exact: true }).click();
  const changes = page.getByRole("region", { name: "Change status", exact: true });
  await changes.getByLabel("Blocked · Reason (required)").fill("Waiting for environment access");
  await submitAndWait(page, changes.getByRole("button", { name: "Blocked", exact: true }));
  await expect(page.locator(".content-heading")).toContainText("Blocked");
  await submitAndWait(page, nextAction.getByRole("button", { name: "Start/resume", exact: true }));
  await submitAndWait(page, page.locator('form[action*="/checklist/"][action*="/toggle/"] button'));
  await page.locator('form[action*="/comment/"] textarea').fill("Result checked by the team.");
  await submitAndWait(page, page.getByRole("button", { name: "Comment", exact: true }));
  await expect(page.getByText("Result checked by the team.", { exact: true })).toBeVisible();
  for (const width of [390, 768, 1440]) {
    await page.setViewportSize({ width, height: 1000 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await expect(completion).toBeVisible();
  }
  await nextAction.locator('[name="justification"]').fill("Checklist and delivery verified.");
  await submitAndWait(page, completion);
  await expect(page.locator(".content-heading")).toContainText("Completed");
  await expect(page.getByRole("link", { name: "Edit", exact: true })).toHaveCount(0);
  await page.goto(`${projectUrl}edit/`);
  await submitAndWait(page, page.locator('form[action*="/complete/"] button'));
  await expect(page.locator("header.content-heading")).toContainText("Completed");
  expect(errors).toEqual([]);
});
