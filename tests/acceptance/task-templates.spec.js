const { expect, test } = require("@playwright/test");

const { submitAndWait, login, resetSession, reveal } = require("./helpers");

async function fillField(page, row, { key, label, type, options = "" }) {
  await page.locator(`#id_fields-${row}-key`).fill(key);
  await page.locator(`#id_fields-${row}-label`).fill(label);
  await page.locator(`#id_fields-${row}-field_type`).selectOption({ label: type });
  if (options) await page.locator(`#id_fields-${row}-options`).fill(options);
  await page.locator(`#id_fields-${row}-required`).check();
}

test("a task template gives its tasks defaults and required fields the assignee fills before completing", async ({ page }) => {
  test.setTimeout(120000);
  page.setDefaultTimeout(10000);
  page.setDefaultNavigationTimeout(30000);
  const suffix = Date.now().toString(36);
  const name = `Certificate change ${suffix}`;
  const title = `Rotate the portal certificate ${suffix}`;
  const status = page.locator(".content-heading .ui-badge").first();

  // 1. Templates are global task configuration: operator.local holds the Settings flows grant.
  await login(page, "operator.local");
  await page.goto("/manage/tasks/templates/create/");
  await page.getByLabel(/^Name/).fill(name);
  await page.locator("#id_priority").selectOption({ label: "High" });
  await page.locator("#id_estimated_hours").fill("3");
  await fillField(page, 0, { key: "risk", label: "Risk", type: "Choice", options: "Low\nHigh" });
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page.getByText("Task template saved.")).toBeVisible();
  await expect(page.getByRole("row").filter({ hasText: name })).toContainText("Active");

  // 2. The task form's picker applies the defaults and asks for the template's field.
  await page.goto("/manage/tasks/create/");
  await page.getByRole("combobox", { name: "Task template" }).selectOption({ label: name });
  await submitAndWait(page, page.getByRole("button", { name: "Apply template", exact: true }));
  await expect(page.locator("#id_priority")).toHaveValue("HIGH");
  await expect(page.locator("#id_estimated_hours")).toHaveValue("3.00");
  // Manual tasks get required values at creation; only generated work skips them (docs/architecture/data-model.md).
  await expect(page.locator("#id_cf_risk")).toHaveAttribute("required", "");
  await page.getByLabel(/^Title/).fill(title);
  await page.locator("#id_assignee").selectOption({ label: "Marta Projetos (marta.projetos)" });
  await (await reveal(page.locator("#id_cf_risk"))).selectOption("High");
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(title);
  const taskUrl = new URL(page.url()).pathname;
  await expect(page.locator(".detail-header-meta")).toContainText("High");
  await expect(page.locator(".detail-header-meta")).toContainText("Marta Projetos");
  await expect(page.locator("summary").filter({ hasText: "Effort" })).toContainText("3.00 h estimated");
  const fields = page.getByRole("region", { name: "Custom fields" });
  await expect(fields).toContainText(name);
  await expect(fields).toContainText("High");

  // The template is retired with one more required field: no longer offered, but its open tasks
  // keep it and need that field before completing (work/custom_fields.py:missing_required).
  // ponytail: a run failing before this leaves its template active, one more picker option elsewhere.
  await page.goto("/manage/tasks/templates/");
  await page.getByRole("row").filter({ hasText: name }).getByRole("link", { name: "Edit" }).click();
  await page.locator("#id_active").uncheck();
  await fillField(page, 1, { key: "rollback", label: "Rollback plan", type: "Text" });
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page.getByText("Task template saved.")).toBeVisible();
  await expect(page.getByRole("row").filter({ hasText: name })).toContainText("Inactive");
  await page.goto("/manage/tasks/create/");
  await expect(page.locator("#task-template option", { hasText: name })).toHaveCount(0);

  // 3. The assignee cannot finish while a required field is empty, and is told which one.
  await resetSession(page);
  await login(page, "marta.projetos");
  await page.goto(taskUrl);
  await expect(fields).toContainText("Required before completing: Rollback plan.");
  await expect(page.locator("#task-completion-gate")).toContainText(
    "Fill in the required fields before completing: Rollback plan.",
  );
  await expect(status).toHaveText("To do");

  // 4. The assignee fills the field in and completes the task.
  await fields.getByRole("link", { name: "Fill in fields", exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`${taskUrl}fields/`));
  await page.getByLabel(/^Rollback plan/).fill("Reinstall the previous certificate from the vault.");
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page.getByText("Custom fields saved.")).toBeVisible();
  await expect(fields).not.toContainText("Required before completing");
  await page.locator('#task-next-action summary').filter({ hasText: 'Complete task' }).click();
  await submitAndWait(page, page.getByRole("button", { name: "Confirm completion", exact: true }));
  await expect(page.getByText("Task status updated.")).toBeVisible();
  await expect(status).toHaveText("Completed");
  await expect(fields).toContainText("Reinstall the previous certificate from the vault.");
});
