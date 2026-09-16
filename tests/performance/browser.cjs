// Browser verification for the isolated performance fixture; run with node.
const { chromium } = require('playwright');
const fs = require('node:fs');
const path = require('node:path');

(async () => {
  const directory = path.resolve(__dirname, '../../artifacts/tests/performance');
  const account = JSON.parse(fs.readFileSync(path.join(directory, 'sessions.json')))[1];
  const browser = await chromium.launch({ headless: true });
  const context = await browser.newContext({ locale: 'en-US' });
  await context.addCookies(Object.entries(account.cookies).map(([name, value]) => ({ name, value, url: 'http://127.0.0.1:18084' })));
  const page = await context.newPage();
  const failures = [];
  page.on('pageerror', error => failures.push(error.message));
  try {
    for (const [name, url] of [
      ['tasks', '/manage/tasks/'],
      ['gantt', `/manage/portfolio/projects/${account.project}/views/gantt/`],
      ['kanban', `/manage/portfolio/projects/${account.project}/views/kanban/`],
    ]) {
      const response = await page.goto('http://127.0.0.1:18084' + url, { timeout: 120000 });
      if (response.status() !== 200 || !page.url().includes(url)) throw new Error(`${name}: invalid response ${response.status()}`);
      await page.locator('main').locator('a, h1, h2').filter({ hasText: /Performance (task|project)/ }).first().waitFor();
      await page.screenshot({ path: path.join(directory, `browser-${name}.png`), fullPage: false });
    }
    if (failures.length) throw new Error(failures.join('\n'));
    console.log('Browser tasks, Gantt and Kanban passed');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
