const { test, expect } = require("@playwright/test");
const AxeBuilder = require("@axe-core/playwright").default;
const { DEFAULT_SCOPE, expectPage, login } = require("./helpers");

const portfolioLists = [
  "/manage/portfolio/projects/",
  "/manage/portfolio/services/",
  "/manage/portfolio/products/",
  "/manage/portfolio/applications/",
  "/manage/portfolio/configuration-items/",
  "/manage/portfolio/processes/",
  "/manage/portfolio/suppliers/",
  "/manage/portfolio/contracts/",
];

test("portfolio lists share responsive status navigation and Projects owns the overview", async ({ page }, testInfo) => {
  // Visit all eight lists at three widths in both themes before the keyboard and axe checks.
  test.setTimeout(360000);
  await login(page, "operator.local");
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));

  for (const theme of ["light", "dark"]) {
    await page.evaluate(value => window.govticTheme.setTheme(value), theme);
    for (const width of [390, 768, 1440]) {
      await page.setViewportSize({ width, height: 900 });
      for (const path of portfolioLists) {
        await page.goto(path);
        await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
        const statusNavigation = page.locator("nav.ui-tabs-line").filter({
          has: page.getByRole("link", { name: "Active", exact: true }),
        });
        await expect(statusNavigation).toBeVisible();
        await expect(statusNavigation.getByRole("link", { name: "Active", exact: true })).toHaveAttribute(
          "aria-current",
          "page",
        );
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
        await statusNavigation.getByRole("link", { name: "Active", exact: true }).focus();
        await expect(statusNavigation.getByRole("link", { name: "Active", exact: true })).toBeFocused();
        if (path === "/manage/portfolio/projects/") {
          await expect(page.getByRole("heading", { name: "Projects", exact: true })).toBeVisible();
          expect(await page.getByText("Relations and dependencies", { exact: true }).count()).toBe(0);
          expect(await page.getByRole("link", { name: "Programs and portfolios", exact: true }).count()).toBe(0);
        }
      }
    }
  }

  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/manage/portfolio/projects/?status=ACTIVE&q=NO-SUCH-PORTFOLIO-RECORD");
  await expect(
    page.getByRole("heading", { name: "No projects found for the active filters." }),
  ).toBeVisible();
  await page.evaluate(() => { document.documentElement.style.fontSize = "200%"; });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  await expect(page.locator("nav.ui-tabs-line")).toBeVisible();
  const accessibility = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"])
    .analyze();
  expect(
    accessibility.violations,
    JSON.stringify(accessibility.violations.map(violation => violation.id)),
  ).toEqual([]);
  await page.evaluate(() => { document.documentElement.style.fontSize = ""; });

  const plannedTab = page.getByRole("link", { name: "Planned", exact: true });
  await plannedTab.focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/status=PLANNED/);

  await page.goto("/manage/portfolio/projects/?status=PLANNED&q=project&page=2");
  const activeUrl = new URL(
    await page.getByRole("link", { name: "Active", exact: true }).getAttribute("href"),
    page.url(),
  );
  expect(activeUrl.searchParams.get("q")).toBe("project");
  expect(activeUrl.searchParams.has("page")).toBe(false);
  await page.goto("/manage/portfolio/projects/?status=&view=gantt");
  await expect(page.locator("#ppm-gantt svg.gantt")).toBeVisible();
  await page.getByText("Programs and portfolios", { exact: true }).click();
  await expect(page.getByRole("heading", { name: "Portfolios", exact: true })).toBeVisible();
  if (testInfo.project.name === "chromium") {
    await page.screenshot({ path: test.info().outputPath("portfolio-projects-gantt.png"), fullPage: true });
  }

  await page.goto("/manage/portfolio/portfolio-management/?view=gantt&health=ATTENTION");
  await expectPage(page, "/manage/portfolio/projects/", { view: "gantt", report_health: "ATTENTION", ...DEFAULT_SCOPE });
  expect(errors).toEqual([]);
});
