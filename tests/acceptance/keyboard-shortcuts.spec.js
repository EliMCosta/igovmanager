const { expect, test } = require("@playwright/test");
const { login, reveal, submitAndWait } = require("./helpers");

test("task and account shortcuts move keyboard focus to their destinations", async ({ page }) => {
  await login(page, "bruno.governanca");
  const title = `Keyboard shortcuts ${Date.now()}`;
  await page.goto("/manage/tasks/create/");
  await page.locator("#id_title").fill(title);
  const assignee = await reveal(page.locator("#id_assignee"));
  const ownOption = await assignee.locator("option").evaluateAll(options =>
    options.find(option => option.textContent.includes("(bruno.governanca)"))?.value);
  expect(ownOption).toBeTruthy();
  await assignee.selectOption(ownOption);
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(title);
  await page.goto(`/manage/tasks/?view=list&q=${encodeURIComponent(title)}`);
  await page.keyboard.press("Tab");
  await expect(page.locator('a[href="#content"]')).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(page.locator('a[href="#task-results"]')).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.locator("#task-results")).toBeFocused();
  const firstTask = page.locator('#task-results a[href*="/manage/tasks/"]').first();
  await expect(firstTask).toHaveCount(1);
  await page.keyboard.press("Tab");
  // Bulk selection may insert a checkbox before the first task link.
  if (!(await firstTask.evaluate((element) => element === document.activeElement))) {
    await page.keyboard.press("Tab");
  }
  await expect(firstTask).toBeFocused();
  await Promise.all([page.waitForURL(/\/manage\/tasks\/[0-9a-f-]+\//), page.keyboard.press("Enter")]);
  const comment = page.locator('form[action*="/comment/"] textarea[name="body"]');
  await expect(comment).toHaveCount(1);
  await page.keyboard.press("Tab");
  await page.keyboard.press("Tab");
  await expect(page.locator('a[href="#id_body"]')).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(comment).toBeFocused();
  const note = `Keyboard validation ${Date.now()}`;
  await page.keyboard.type(note);
  await expect(comment).toHaveValue(note);
  await page.keyboard.press("Tab");
  await Promise.all([page.waitForNavigation(), page.keyboard.press("Enter")]);
  await expect(page.locator("main")).toContainText(note);
  await expect(page.locator("#content")).toBeFocused();
  await page.keyboard.press("Shift+Tab");
  await expect(page.locator("#account-menu-toggle")).toBeFocused();
  // The shortcut also works from the beginning of a new page.
  await page.goto(new URL(page.url()).pathname + "?keyboard-test=account");
  await page.keyboard.press("Tab");
  await page.keyboard.press("Tab");
  await page.keyboard.press("Tab");
  await expect(page.locator('a[href="#account-menu-toggle"]')).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.locator("#account-menu-toggle")).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.locator("#user-menu-popup")).toBeVisible();
});

test("mobile navigation makes every skip link inert while the menu is open", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 900 });
  await login(page, "bruno.governanca");
  await page.goto("/manage/tasks/?view=list");
  await page.getByRole("button", { name: "Open menu", exact: true }).click();
  for (const link of await page.locator(".skip-link").all()) {
    expect(await link.evaluate((element) => element.inert)).toBe(true);
  }
  await page.keyboard.press("Escape");
  for (const link of await page.locator(".skip-link").all()) {
    expect(await link.evaluate((element) => element.inert)).toBe(false);
  }
});
