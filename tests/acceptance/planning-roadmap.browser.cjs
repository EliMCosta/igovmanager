/* Read-only checks against an isolated compliance_risk journey already running. */
const fs = require('node:fs');
const path = require('node:path');
const { chromium, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const { login } = require('./helpers');
async function main() {
  const source = path.resolve(process.env.GRC_JOURNEY_OUTPUT);
  const out = path.resolve(process.env.ROADMAP_OUTPUT);
  fs.mkdirSync(out, { recursive: true });
  const setup = JSON.parse(fs.readFileSync(path.join(source, 'setup.json')));
  const steps = JSON.parse(fs.readFileSync(path.join(source, 'steps.json')));
  const revisionStep = steps.find(s => s.key === 'planning-revision-created');
  expect(revisionStep, 'The journey must record the created planning revision').toBeDefined();
  const revision = new URL(revisionStep.url).searchParams.get('revision');
  expect(revision, 'The recorded URL must select a revision').toBeTruthy();
  expect(revision).toBe(revisionStep.revision);
  expect(revisionStep.actor, 'The journey must record the planning actor').toBeTruthy();
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext({baseURL: setup.baseURL, reducedMotion: 'reduce'});
    const page = await context.newPage();
    await login(page, revisionStep.actor);
    await checkRoadmap(page, revisionStep.url, revision, out);
  } finally { await browser.close(); }
}

async function checkRoadmap(page, revisionURL, revision, out) {
  expect(revision, 'A selected revision is required').toBeTruthy();
  await page.goto(revisionURL);
  expect(new URL(page.url()).searchParams.get('revision')).toBe(revision);
  const roadmap = page.locator('#planning-progress');
  await expect(roadmap).toBeVisible();
  const openRoadmap = async () => {
    const details = roadmap.locator('.planning-roadmap');
    if (!await details.evaluate(el => el.open)) {
      await details.locator(':scope > summary').focus();
      await page.keyboard.press('Enter');
    }
  };
  await openRoadmap();
  const shortcuts = roadmap.getByText('Planning shortcuts', {exact: true});
  await shortcuts.focus(); await page.keyboard.press('Enter');
  const actions = roadmap.getByRole('link', {name: 'Go to Actions and delivery', exact:true});
  await expect(actions).toBeVisible();
  await actions.focus();
  await Promise.all([page.waitForNavigation(), page.keyboard.press('Enter')]);
  expect(new URL(page.url()).searchParams.get('revision')).toBe(revision);
  expect(new URL(page.url()).searchParams.get('section')).toBe('actions');
  const measurements = [];
  for (const width of [1440, 768, 390]) {
    await page.setViewportSize({width, height: 900});
    await openRoadmap();
    const summary = roadmap.locator('[data-grc-dependencies] > summary');
    if (!await summary.evaluate(el => el.parentElement.open)) await summary.click();
    const size = await page.evaluate(() => ({document:document.documentElement.scrollWidth, viewport:innerWidth}));
    expect(size.document).toBeLessThanOrEqual(size.viewport + 1);
    await page.screenshot({path:path.join(out, `roadmap-${width}.png`), fullPage:true});
    measurements.push(size);
  }
  await page.addStyleTag({content:'html {font-size: 200% !important}'});
  await expect(roadmap.getByRole('heading', {name:'Revision roadmap'})).toBeVisible();
  await page.screenshot({path:path.join(out,'roadmap-200-percent.png'), fullPage:true});
  const axe = await new AxeBuilder({page}).withTags(['wcag2a','wcag2aa','wcag21aa']).analyze();
  expect(axe.violations).toEqual([]);
  fs.writeFileSync(path.join(out,'results.json'),JSON.stringify({status:'PASSED', revisionPreserved:true, keyboardShortcut:true, measurements, axeViolations:axe.violations, axePasses:axe.passes.length},null,2));
}

module.exports = { checkRoadmap };
if (require.main === module) main().catch(error => {console.error(error);process.exitCode=1;});
