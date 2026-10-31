const { test, expect } = require('@playwright/test');

async function mount(page, { multiple = false, enhanced = true, dependent = false, errorTarget = 'id_target' } = {}) {
  await page.setContent(`
    <main>
      <div data-error-summary tabindex="-1"><a href="#${errorTarget}">Choose a target</a></div>
      <form>
        <details>
          <summary>Target details</summary>
          <div id="target-field" data-field-name="target">
            <label for="id_target">Target</label>
            <select id="id_target" name="target" data-searchable ${multiple ? 'multiple' : ''} ${dependent ? 'data-dependent-selection' : ''}>
              ${multiple ? '' : '<option value="">Choose a target</option>'}
              <option value="a" data-origin-key="task">Task Alpha</option>
              <option value="b" data-origin-key="project" selected>Project Beta</option>
            </select>
            <div data-searchable-search data-remove-label="Remove" hidden>
              <label for="id_target_search">Search target</label>
              <input type="search" id="id_target_search" data-searchable-query>
              <label for="id_origin">Origin</label>
              <select id="id_origin" data-searchable-origin>
                <option value="">All origins</option>
                <option value="task">Task</option>
                <option value="project">Project</option>
              </select>
              <p data-searchable-empty hidden>No matching options</p>
            </div>
          </div>
        </details>
        <button>Save</button>
      </form>
    </main>`);
  await page.addStyleTag({ path: 'static/css/igovmanager.css' });
  await page.evaluate(() => { window.gettext = message => message; });
  await page.addScriptTag({ path: 'static/js/app.js' });
  if (enhanced) await page.addScriptTag({ path: 'static/js/searchable-select.js' });
}

test('selection keeps the combobox active option attached to its listbox', async ({ page }) => {
  await mount(page, { multiple: true });
  await page.locator('summary').click();
  const query = page.locator('#id_target_search');
  await query.fill('alpha');
  await page.locator('.ts-dropdown [data-value="a"]').click();
  expect(await page.locator('form').evaluate(form => new FormData(form).getAll('target'))).toEqual(['b', 'a']);
  await query.fill('beta');
  await page.locator('#id_target').evaluate(select => {
    select.querySelector('[value="a"]').selected = false;
    select.dispatchEvent(new Event('change', {bubbles: true}));
  });
  await expect.poll(() => query.evaluate(input => {
    const active = input.getAttribute('aria-activedescendant');
    return !active || Boolean(document.getElementById(active)?.closest('[role="listbox"]'));
  })).toBe(true);
});

test('pointer submission survives leaving a wrapped multiple selection', async ({ page }) => {
  await page.setViewportSize({width: 320, height: 900});
  await mount(page, {multiple: true});
  await page.addStyleTag({content: '#target-field { width: 180px; } .ts-control > input { flex-basis: 100% !important; }'});
  await page.locator('summary').click();
  await page.locator('#id_target_search').fill('alpha');
  await page.locator('.ts-dropdown [data-value="a"]').click();
  await page.locator('#id_target_search').press('Escape');
  await page.locator('form').evaluate(form => form.addEventListener('submit', event => {
    event.preventDefault();
    form.dataset.saved = 'true';
  }));
  await page.getByRole('button', {name: 'Save', exact: true}).click();
  await expect(page.locator('form')).toHaveAttribute('data-saved', 'true');
});

for (const multiple of [false, true]) {
  test(`origin filters ${multiple ? 'multiple' : 'single'} choices with an empty search`, async ({ page }) => {
    await mount(page, { multiple });
    await page.locator('summary').click();
    const origin = page.locator('#id_origin');
    const query = page.locator('#id_target_search');
    const choices = page.locator('.ts-dropdown [data-selectable]');
    const taskChoices = multiple ? ['Task Alpha'] : ['Choose a target', 'Task Alpha'];

    await origin.selectOption('task');
    await page.locator('.ts-control').click();
    await expect(query).toHaveValue('');
    await expect(choices).toHaveText(taskChoices);
    await query.fill('alpha');
    await expect(choices).toHaveText(['Task Alpha']);
    await query.fill('');
    await expect(choices).toHaveText(taskChoices);
    // Filtering must preserve a selection from another origin and its submitted value.
    expect(await page.locator('form').evaluate(form => new FormData(form).getAll('target'))).toEqual(['b']);

    await origin.selectOption('project');
    await page.locator('.ts-control').click();
    await expect(choices).toHaveText(multiple ? ['Project Beta'] : ['Choose a target', 'Project Beta']);
    await query.fill('alpha');
    await expect(choices).toHaveCount(0);
    await expect(page.locator('[data-searchable-empty]')).toBeVisible();
    await query.fill('');
    await origin.selectOption('');
    await page.locator('.ts-control').click();
    await expect(choices).toHaveCount(multiple ? 2 : 3);

    await origin.selectOption('task');
    await page.locator('#id_target').evaluate(select => {
      const task = new Option('Task Gamma', 'c');
      task.dataset.originKey = 'task';
      const project = new Option('Project Delta', 'd', true, true);
      project.dataset.originKey = 'project';
      select.replaceChildren(task, project);
      select.dispatchEvent(new CustomEvent('htmx:afterSwap', { bubbles: true }));
    });
    await page.locator('.ts-control').click();
    await expect(choices).toHaveText(['Task Gamma']);
    expect(await page.locator('form').evaluate(form => new FormData(form).getAll('target'))).toEqual(['d']);
    await origin.selectOption('project');
    await page.locator('.ts-control').click();
    await expect(choices).toHaveText(['Project Delta']);
  });
}

for (const errorTarget of ['id_target', 'target-field']) {
  test(`error summary focuses and opens the visible picker through ${errorTarget}`, async ({ page }) => {
    await mount(page, { errorTarget });
    const link = page.locator('[data-error-summary] a');
    await link.focus();
    await link.press('Enter');
    await expect(page.locator('details')).toHaveAttribute('open', '');
    await expect(page.locator('#id_target_search')).toBeFocused();
    await expect(page.locator('.ts-dropdown')).toBeVisible();
    await page.locator('#id_target_search').fill('alpha');
    await page.locator('#id_target_search').press('Enter');
    await expect(page.locator('#id_target')).toHaveValue('a');
  });
}

test('error summary still focuses a native select without enhancement', async ({ page }) => {
  await mount(page, { enhanced: false });
  await page.locator('[data-error-summary] a').click();
  await expect(page.locator('details')).toHaveAttribute('open', '');
  await expect(page.locator('#id_target')).toBeFocused();
});

test('dependent choices preserve a valid person and clear an ineligible person without selecting a replacement', async ({ page }) => {
  await mount(page, {dependent: true});
  await page.locator('summary').click();
  await page.locator('form').evaluate(form => {
    const input = document.createElement('input');
    input.name = 'description';
    input.value = 'Keep the prepared work';
    form.append(input);
  });
  const swap = html => page.locator('#id_target').evaluate((select, html) => {
    select.innerHTML = html;
    select.dispatchEvent(new CustomEvent('htmx:afterSwap', {bubbles: true}));
  }, html);

  await swap('<option value="">Choose a person</option><option value="b" selected>Person Beta</option><option value="c">Person Gamma</option>');
  await expect(page.locator('#id_target')).toHaveValue('b');
  await expect(page.locator('.ts-control .item')).toHaveText('Person Beta');
  await swap('<option value="">Choose a person</option><option value="c">Person Gamma</option><option value="d">Person Delta</option>');
  await expect(page.locator('#id_target')).toHaveValue('');
  await expect(page.locator('.ts-control .item')).toHaveAttribute('data-value', '');
  await expect(page.getByRole('status')).toHaveText('The previous selection is no longer eligible. Choose a person from the updated list.');
  await expect(page.getByRole('status')).toBeVisible();
  expect(await page.locator('form').evaluate(form => Object.fromEntries(new FormData(form)))).toEqual({target: '', description: 'Keep the prepared work'});
});
