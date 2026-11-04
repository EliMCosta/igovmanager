const {expect} = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;

async function checkPageHelp(page) {
  const opener = page.locator('[data-dialog-open="page-help"]');
  const dialog = page.locator('#page-help');
  await expect(opener).toHaveCount(1);
  await expect(dialog).not.toBeVisible();
  const original = page.url();
  const destination = new URL(await opener.getAttribute('href'), original);
  expect(destination.pathname).toMatch(/\/help\/$/);
  await opener.focus();
  await page.keyboard.press('Enter');
  await expect(dialog).toBeVisible();
  await expect(page).toHaveURL(original);
  const withinDialog = () => dialog.evaluate(el => el.contains(document.activeElement));
  await expect.poll(withinDialog).toBe(true);
  for (let index = 0; index < 6; index++) {
    await page.keyboard.press('Tab');
    await expect.poll(withinDialog).toBe(true);
  }
  // Audit the settled dialog, not the intermediate colours of its entrance animation.
  await dialog.evaluate(el => Promise.all(el.getAnimations().map(animation => animation.finished.catch(() => {}))));
  await expect.poll(() => dialog.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  const audit = await new AxeBuilder({page}).include('#page-help').withTags(['wcag2a','wcag2aa','wcag21aa','wcag22aa']).analyze();
  expect(audit.violations).toEqual([]);
  await page.keyboard.press('Escape');
  await expect(dialog).not.toBeVisible();
  await expect(opener).toBeFocused();
  await opener.press('Enter');
  await dialog.locator('[data-dialog-close]').click();
  await expect(dialog).not.toBeVisible();
  await expect(opener).toBeFocused();
  return {helpKeyboard:true, helpFocusRestored:true, helpAxe:0};
}

module.exports = {checkPageHelp};
