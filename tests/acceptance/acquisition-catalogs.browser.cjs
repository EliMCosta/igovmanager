const { expect } = require('@playwright/test');
const { reveal, submitAndWait } = require('./helpers');

async function acquisitionScenario(page, { contractId, suffix = Date.now().toString() }) {
  const csv = (description) => Buffer.from('\ufeffcode;description;nature;active;level_1_code;level_1_name\n001;' + description + ';GOODS;true;01;Equipment\n');
  await page.goto('/manage/portfolio/acquisition-catalogs/new/');
  await page.locator('#id_identifier').fill(`browser-${suffix}`);
  await page.locator('#id_name').fill(`Browser catalog ${suffix}`);
  await page.locator('#id_nature').selectOption('GOODS');
  await submitAndWait(page, page.getByRole('button', { name: 'Save', exact: true }));
  const catalogUrl = page.url();
  async function uploadAndPublish(description) {
    await page.goto(catalogUrl);
    await page.getByRole('link', { name: 'Upload version', exact: true }).click();
    // Use a one-level profile created through the same configuration form.
    await page.locator('#id_profile').selectOption({ label: `Browser profile ${suffix}` });
    await page.locator('#id_file').setInputFiles({ name: 'catalog.csv', mimeType: 'text/csv', buffer: csv(description) });
    await submitAndWait(page, page.getByRole('button', { name: 'Save', exact: true }));
    await expect.poll(async () => { await page.reload(); return page.locator('main').innerText(); }, { timeout: 60000 }).toContain('Ready to publish');
    page.once('dialog', dialog => dialog.accept());
    await submitAndWait(page, page.getByRole('button', { name: 'Publish version', exact: true }));
    await expect(page.getByRole('heading', { name: 'Published', exact: true })).toBeVisible();
    await expect.poll(async () => { await page.reload(); return page.getByText('Processing in the background.', { exact: false }).count(); }, { timeout: 60000 }).toBe(0);
    return page.url();
  }
  await page.goto('/manage/portfolio/acquisition-catalogs/profiles/new/');
  await expect(page.locator('[data-form-sections-nav]')).toHaveAttribute('data-enhanced', 'true');
  const profileForm = page.locator('.form-panel form');
  await (await reveal(profileForm.locator('#id_name'))).fill(`Browser profile ${suffix}`);
  await profileForm.locator('#id_encoding').selectOption('utf-8-sig');
  await profileForm.locator('#id_code').fill('code');
  await profileForm.locator('#id_description').fill('description');
  await (await reveal(profileForm.locator('#id_nature_default'))).selectOption('GOODS');
  await (await reveal(profileForm.locator('#id_level_1_label'))).fill('Group');
  await profileForm.locator('#id_level_1_code').fill('level_1_code');
  await profileForm.locator('#id_level_1_name').fill('level_1_name');
  await expect(page).toHaveURL(/#id_level_1_label_section$/);
  const saveProfile = profileForm.getByRole('button', { name: 'Save', exact: true });
  await saveProfile.scrollIntoViewIfNeeded();
  // Wait for both the POST and the redirected list document instead of bare waitForNavigation,
  // which can resolve early on same-document section-nav history.pushState events.
  const [profileResponse] = await Promise.all([
    page.waitForResponse(
      response => response.request().method() === 'POST'
        && new URL(response.url()).pathname === '/manage/portfolio/acquisition-catalogs/profiles/new/',
    ),
    page.waitForURL(
      url => url.pathname === '/manage/portfolio/acquisition-catalogs/',
      { waitUntil: 'domcontentloaded' },
    ),
    saveProfile.click(),
  ]);
  expect(profileResponse.status()).toBe(302);
  await expect(page).toHaveURL(url => url.pathname === "/manage/portfolio/acquisition-catalogs/");
  await uploadAndPublish(`Original browser item ${suffix}`);
  await page.goto(`/manage/portfolio/acquisition-items/new/?contract=${contractId}&q=${encodeURIComponent(`Original browser item ${suffix}`)}`);
  await page.getByRole('link', { name: 'Select 001', exact: true }).click();
  await page.locator('#id_reference_date').fill('2026-09-16');
  await page.locator('#id_description').fill(`Acquisition browser ${suffix}`);
  await submitAndWait(page, page.getByRole('button', { name: 'Save', exact: true }));
  await expect(page).toHaveURL(url => url.pathname === "/manage/portfolio/acquisition-items/" && url.searchParams.get("contract") === contractId);
  await page.getByRole('row').filter({ hasText: `Acquisition browser ${suffix}` }).locator('details > summary').filter({ hasText: 'Classification' }).click();
  await expect(page.getByText(`Original browser item ${suffix}`, { exact: false }).first()).toBeVisible();
  const versionUrl = await uploadAndPublish(`Replacement browser item ${suffix}`);
  await page.getByRole('link', { name: 'Reconcile classifications', exact: true }).click();
  await page.getByRole('checkbox').check();
  await page.locator('#target').selectOption({ label: `001 — Replacement browser item ${suffix}` });
  await page.locator('#reason').fill('Equivalent verified against the official source.');
  await submitAndWait(page, page.getByRole('button', { name: 'Record decision', exact: true }));
  await expect(page.getByText('No pending acquisitions found.', { exact: true })).toBeVisible();
  await page.goto(`/manage/portfolio/acquisition-items/?contract=${contractId}`);
  const row = page.getByRole('row').filter({ hasText: `Acquisition browser ${suffix}` });
  await expect(row).toContainText(`Original browser item ${suffix}`);
  await expect(row).toContainText(`Replacement browser item ${suffix}`);
  for (const width of [1440, 768, 390]) {
    await page.setViewportSize({ width, height: 960 });
    await expect(row).toBeVisible();
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
    expect(overflow).toBe(false);
  }
  await page.keyboard.press('Tab');
  expect(await page.evaluate(() => document.activeElement.tagName)).not.toBe('BODY');
  return { catalogUrl, versionUrl, classificationDescription: `Replacement browser item ${suffix}` };
}
module.exports = { acquisitionScenario };
