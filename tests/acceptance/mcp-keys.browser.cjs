const { chromium, expect } = require('@playwright/test');
const AxeBuilder = require('@axe-core/playwright').default;
const fs = require('node:fs');
const data = JSON.parse(fs.readFileSync(0, 'utf8'));

(async () => {
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext({ locale: 'pt-BR', reducedMotion: 'reduce' });
    await context.addCookies([{ name: 'sessionid', value: data.session, url: data.base }]);
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: 1000 });
      await page.goto(new URL(data.url, data.base).href);
      const panel = page.locator('section[aria-labelledby="my-keys-title"]');
      const active = panel.getByRole('link', { name: 'Ativas', exact: true });
      const inactive = panel.getByRole('link', { name: 'Revogadas e expiradas', exact: true });
      await expect(active).toHaveAttribute('aria-current', 'page');
      await expect(panel.locator('tbody tr')).toHaveCount(1);
      await expect(panel.locator('.list-pagination')).toHaveCount(0);
      // Native links support Tab and Enter without requiring JavaScript tab behavior.
      await active.focus();
      await page.keyboard.press('Tab');
      await expect(inactive).toBeFocused();
      await page.keyboard.press('Enter');
      await expect(inactive).toHaveAttribute('aria-current', 'page');
      await expect(panel.locator('tbody tr')).toHaveCount(30);
      await expect(panel.getByText('Revogado', { exact: true })).toHaveCount(1);
      await expect(panel.getByText('Vencido', { exact: true }).first()).toBeVisible();
      await expect(panel.getByRole('button', { name: 'Revogar', exact: true })).toHaveCount(0);
      await page.screenshot({ path: `${data.artifacts}/page-${width}.png`, fullPage: true });
      const overflow = await page.evaluate(() => ({
        width: innerWidth,
        document: document.documentElement.scrollWidth,
        elements: [...document.querySelectorAll('main *')].filter(el => el.getBoundingClientRect().right > innerWidth + 1)
          .slice(0, 8).map(el => ({ tag: el.tagName, class: el.className, right: el.getBoundingClientRect().right })),
      }));
      expect(overflow.document, JSON.stringify(overflow)).toBeLessThanOrEqual(width + 1);
      const report = await new AxeBuilder({ page }).include('section[aria-labelledby="my-keys-title"]')
        .withTags(['wcag2a', 'wcag2aa', 'wcag21aa']).analyze();
      expect(report.violations.map(v => ({ id: v.id, targets: v.nodes.map(n => n.target) }))).toEqual([]);
      await panel.screenshot({ path: `${data.artifacts}/keys-${width}.png` });
      const scope = new URL(page.url()).searchParams.get('scope_unit');
      await panel.getByRole('link', { name: 'Próxima', exact: true }).click();
      await expect(panel.locator('tbody tr')).toHaveCount(2);
      expect(new URL(page.url()).searchParams.get('tab')).toBe('inactive');
      expect(new URL(page.url()).searchParams.get('scope_unit')).toBe(scope);
      await expect(inactive).toHaveAttribute('aria-current', 'page');
      await active.click();
      await expect(panel.locator('tbody tr')).toHaveCount(1);
      expect(new URL(page.url()).searchParams.has('page')).toBe(false);
    }
    expect(errors).toEqual([]);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
