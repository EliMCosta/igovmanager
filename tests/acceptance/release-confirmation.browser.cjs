const fs = require('fs');
const assert = require('assert/strict');
const browsers = require('playwright');
const fixture = JSON.parse(fs.readFileSync('/fixtures/fixture.json', 'utf8'));
const results = [];
(async () => {
  for (const engine of ['chromium', 'firefox', 'webkit']) {
    const browser = await browsers[engine].launch();
    for (const width of [1440, 390]) {
      const context = await browser.newContext({
        locale: 'en-US', timezoneId: 'UTC', viewport: {width, height: 1000},
      });
      await context.addCookies([{name: 'sessionid', value: fixture.session,
        domain: new URL(fixture.base_url).hostname, path: '/'}]);
      const page = await context.newPage();
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      await page.goto(fixture.base_url + fixture.path);
      const form = page.locator('form').filter({has: page.locator('[name=result]')});
      assert.equal(await form.count(), 1);
      for (const name of ['notes', 'performed_by', 'performed_at']) {
        assert.equal(await form.locator(`[name=${name}]`).count(), 1);
      }
      assert.equal(await form.locator('[name=result]:checked').count(), 0);
      assert.equal(await form.locator('[name=performed_by]').inputValue(), 'Dana Architect');
      const timestamp = form.locator('[name=performed_at]');
      assert.match(await timestamp.getAttribute('value'), /T\d{2}:\d{2}:\d{2}\.\d{3}$/);
      // Native controls may omit trailing zeroes without changing the instant.
      assert(await timestamp.evaluate(element =>
        new Date(element.value).getTime() === new Date(element.getAttribute('value')).getTime()));
      await form.locator('[name=notes]').fill('Result checked against the execution evidence.');
      assert.equal(await form.evaluate(element => element.checkValidity()), false);
      const success = form.getByRole('radio', {name: 'Success', exact: true});
      await success.focus();
      await page.keyboard.press('Space');
      assert.equal(await success.isChecked(), true);
      await page.keyboard.press('ArrowRight');
      assert.equal(await form.getByRole('radio', {name: 'Failure', exact: true}).isChecked(), true);
      assert.equal(await success.isChecked(), false);
      assert.equal(await form.evaluate(element => element.checkValidity()), true);
      assert.equal(await form.getByRole('button', {name: 'Confirm result', exact: true}).count(), 1);
      await page.route('**/static/confirmation-test-axe.js', route => route.fulfill({
        contentType: 'application/javascript', body: fs.readFileSync('/app/node_modules/axe-core/axe.min.js'),
      }));
      await page.addScriptTag({url: fixture.base_url + '/static/confirmation-test-axe.js'});
      for (const enlarged of [false, true]) {
        if (enlarged) await page.evaluate(() => document.documentElement.style.fontSize = '200%');
        await form.scrollIntoViewIfNeeded();
        const violations = await page.evaluate(async () => (await axe.run(document, {
          runOnly: {type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21aa']},
        })).violations.map(v => ({id: v.id, impact: v.impact, targets: v.nodes.map(n => n.target)})));
        const documentOverflow = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1);
        const overflow = await form.evaluate(element =>
          element.scrollWidth > element.clientWidth + 1 || element.getBoundingClientRect().right > innerWidth + 1);
        const label = `${engine}-${width}${enlarged ? '-200' : ''}`;
        await page.screenshot({path: `/screenshots/${label}.png`, fullPage: true});
        await form.screenshot({path: `/screenshots/${label}-form.png`});
        const overflowingElements = documentOverflow ? await page.evaluate(() => [...document.querySelectorAll('*')]
          .filter(e => e.getBoundingClientRect().right > innerWidth + 1)
          .map(e => ({tag: e.tagName, id: e.id, classes: e.className, right: e.getBoundingClientRect().right}))) : [];
        results.push({label, engine, width, enlarged, violations, overflow, documentOverflow,
          overflowingElements, errors});
        fs.writeFileSync('/screenshots/results.json', JSON.stringify(results, null, 2));
        assert.deepEqual(violations, [], label);
        assert.equal(overflow, false, label);
        assert.deepEqual(errors, [], label);
      }
      await context.close();
    }
    await browser.close();
  }
})().catch(error => {console.error(error); process.exit(1);});
