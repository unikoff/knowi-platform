import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { createRequire } from 'node:module';
import { setTimeout as delay } from 'node:timers/promises';

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.CORP604_PLAYWRIGHT_MODULE ?? 'playwright');
const fixture = new URL('/src/features/analytics-tracker/windows-fixture.html?ownership=1&presence=1&v2=0',
  process.argv[2] ?? 'http://127.0.0.1:5524');
assert.equal(fixture.hostname, '127.0.0.1');
const start = Date.parse('2026-11-27T06:14:50.000Z');
const subject = 'c3333333-3333-4333-8333-333333333333';
const events = [], errors = [];
let claimFrom;
function canonical(value) {
  if (Array.isArray(value)) return '[' + value.map(canonical).join(',') + ']';
  if (value && typeof value === 'object')
    return '{' + Object.keys(value).sort().map(key => JSON.stringify(key) + ':' + canonical(value[key])).join(',') + '}';
  return JSON.stringify(value);
}
const browser = await chromium.launch({ channel: 'chromium' });
try {
  const context = await browser.newContext();
  await context.route('**/api/analytics/**', async route => {
    try {
      const req = route.request(), path = new URL(req.url()).pathname, body = req.postDataJSON();
      const now = await req.frame().page().evaluate(() => Date.now());
      if (path.endsWith('/windows/grant')) {
        const result = { protocol_version: 1, writer_id: body.writer_id, writer_generation: body.writer_generation,
          subject_ref: subject, grant: 'synthetic', server_time: new Date(now).toISOString(),
          ownership_server_time: new Date(now).toISOString(), expires_at: new Date(now + 300_000).toISOString() };
        if (body.ownership === 'probe') result.ownership_ready = true;
        if (body.ownership === 'claim' || body.ownership === 'renew') {
          if (body.ownership === 'claim') claimFrom ??= now;
          result.writer_generation = 4;
          result.ownership = { valid_from: new Date(claimFrom).toISOString(),
            valid_until: new Date(claimFrom + 7 * 86400000).toISOString(), server_epoch: 4, current: true };
        }
        await route.fulfill({ status: 200, json: result });
      } else if (path.endsWith('/windows/presence')) {
        events.push(body);
        await route.fulfill({ status: 204 });
      } else if (path.endsWith('/windows/batch')) {
        const row = body.windows[0], hash = createHash('sha256').update(canonical(row)).digest('hex');
        const confirmed = { writer_id: row.writer_id, writer_generation: row.writer_generation, server_epoch: row.server_epoch,
          seq: row.seq, payload_hash: hash, revision: row.seq, stats: row.stats, client_final: row.client_final,
          rebase_at: new Date(claimFrom).toISOString() };
        await route.fulfill({ status: 200, json: { protocol_version: 1, items: [{ ...row, index: 0, payload_hash: hash,
          status: 'committed', code: 'committed', confirmed, confirmed_contribution: confirmed }] } });
      } else assert.fail('Unexpected endpoint: ' + path);
    } catch (error) { errors.push(String(error)); await route.abort().catch(() => {}); }
  });
  const page = await context.newPage();
  await page.clock.install({ time: new Date(start) });
  await page.clock.pauseAt(new Date(start));
  await page.goto(fixture.href);
  await page.bringToFront();
  await page.locator('#start').click();
  let ready = false;
  for (let i = 0; i < 200; i++) {
    ready = Boolean((await page.evaluate(() => window.windowFixture.inspect()))?.ready);
    if (ready) break;
    await delay(20);
  }
  assert.equal(ready, true, 'ownership was not ready');
  await delay(150);
  await page.clock.runFor(5000);
  await delay(150);
  for (let i = 0; i < 7; i++) { await page.clock.runFor(5000); await delay(25); }
  const course = () => events.filter(row => row.tool_id === null && row.course_id === 'backend');
  const lesson = () => events.filter(row => row.lesson_id === '71');
  assert.ok(course().some(row => row.slot_no === 37));
  assert.ok(lesson().some(row => row.slot_no === 37), JSON.stringify(events));
  assert.ok(lesson().some(row => row.slot_no === 38), 'active focused lesson was not observed in the next quarter');
  assert.equal(course().some(row => row.slot_no === 38), false, 'timer invented another course opening');
  for (let i = 0; i < 180; i++) { await page.clock.runFor(5000); await delay(2); }
  assert.equal(lesson().some(row => row.slot_no === 39), false, 'idle context incorrectly crossed into another quarter');
  assert.equal(course().some(row => row.slot_no === 39), false, 'timer invented another course opening');
  await page.keyboard.press('a');
  for (let i = 0; i < 4; i++) { await page.clock.runFor(5000); await delay(25); }
  assert.ok(lesson().some(row => row.slot_no === 39), 'a new real input did not restore presence');
  assert.deepEqual(errors, []);
  console.log('presence quarter/idle/reactivation browser scenario PASS');
} finally { await browser.close(); }
