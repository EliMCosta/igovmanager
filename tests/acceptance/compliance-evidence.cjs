/* Optional semantic evidence for the existing acceptance scenarios. */
const fs = require('node:fs');
const path = require('node:path');
const actors = new WeakMap();
let sequence = 0;
function actor(page, username) { actors.set(page, username); }
async function capture(page, title, details = {}) {
  const output = process.env.GRC_EVIDENCE_OUTPUT;
  if (!output) return;
  fs.mkdirSync(path.join(output, 'screenshots'), {recursive:true});
  const image = `screenshots/${String(++sequence).padStart(4,'0')}.png`;
  await page.screenshot({path:path.join(output,image),fullPage:true,animations:'disabled',mask:[page.locator('input[type=password]')]});
  const setupFile=path.join(output,'..','setup.json');
  const assignments=fs.existsSync(setupFile)?JSON.parse(fs.readFileSync(setupFile)).actor_roles||{}:{};
  const username=actors.get(page)||'anonymous';
  const step = {number:sequence,title,actor:username,role:assignments[username],url:page.url(),time:new Date().toISOString(),image,...details};
  fs.appendFileSync(path.join(output,'steps.jsonl'),JSON.stringify(step)+'\n');
}
module.exports = {actor,capture};
