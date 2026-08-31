const { expect, test } = require("@playwright/test");

const { login } = require("./helpers");

test("projetos e tarefas integram navegação, filtros e caixas de trabalho", async ({
  page,
}) => {
  await login(page, "admin.local");

  let response = await page.goto("/gestao/tarefas/");
  expect(response.status()).toBe(200);
  await expect(page.getByRole("heading", { name: "Tarefas", exact: true })).toBeVisible();
  const tabs = page.getByRole("navigation", { name: "Caixas de tarefas" });
  for (const name of [
    "Minhas",
    "Pools disponíveis",
    "Acompanhando",
    "Sob gestão",
    "Operação",
  ]) {
    await expect(tabs.getByRole("link", { name, exact: true })).toBeVisible();
  }
  await expect(page.getByRole("form", { name: "Filtrar tarefas" })).toBeVisible();
  await tabs.getByRole("link", { name: "Operação", exact: true }).click();
  await expect(tabs.getByRole("link", { name: "Operação", exact: true })).toHaveClass(
    /active/,
  );

  response = await page.goto("/gestao/projetos/");
  expect(response.status()).toBe(200);
  await expect(page.getByRole("heading", { name: "Projetos", exact: true })).toBeVisible();
  await expect(page.getByRole("form", { name: "Filtrar projetos" })).toBeVisible();

  response = await page.goto("/gestao/pendencias/");
  expect(response.status()).toBe(404);
});

