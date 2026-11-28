import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { createRequire } from 'node:module';
import { setTimeout as delay } from 'node:timers/promises';

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.CORP604_PLAYWRIGHT_MODULE ?? 'playwright');
const fixture = new URL('/src/features/analytics-tracker/windows-fixture.html?ownership=1&v2=0', process.argv[2] ?? 'http://127.0.0.1:5514');
assert.equal(fixture.hostname, '127.0.0.1');
const start = Date.parse('2026-11-27T06:00:10.000Z');
const subject = 'c3333333-3333-4333-8333-333333333333';
const snapshot = { activity_date: '2026-11-27', slot_no: 37, writer_id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
  writer_generation: 1, server_epoch: 1, seq: 1, stats: [{ tool_id: 'theory', course_id: 'backend', lesson_id: '71', active_ms: 2000 }],
  catalog_versions: { backend: 'backend-v1' }, client_final: false };
function canonical(value) {
  if (Array.isArray(value)) return '[' + value.map(canonical).join(',') + ']';
  if (value && typeof value === 'object')
    return '{' + Object.keys(value).sort().map(key => JSON.stringify(key) + ':' + canonical(value[key])).join(',') + '}';
  return JSON.stringify(value);
}
const digest = createHash('sha256').update(canonical(snapshot)).digest('hex');
const browser = await chromium.launch({ channel: 'chromium' });
try {
  for (const scenario of ['confirmed', 'missing', 'dirty', 'active-lease', 'unknown']) {
    const context = await browser.newContext();
    let claims = 0, receipts = 0, probes = 0, fresh = 0, claimFrom;
    const errors = [];
    await context.route('**/api/analytics/**', async route => {
      try {
        const request = route.request(), path = new URL(request.url()).pathname, body = request.postDataJSON();
        const now = await request.frame().page().evaluate(() => Date.now());
        if (path.endsWith('/windows/grant')) {
          const response = { protocol_version: 1, writer_id: body.writer_id, writer_generation: body.writer_generation,
            subject_ref: subject, grant: 'synthetic', server_time: new Date(now).toISOString(),
            expires_at: new Date(now + 300_000).toISOString() };
          if (body.ownership) response.ownership_server_time = new Date(now).toISOString();
          if (body.ownership === 'probe') { probes++; response.ownership_ready = true; }
          if (body.ownership === 'claim' || body.ownership === 'renew') {
            if (body.ownership === 'claim') { claims++; claimFrom ??= now; }
            assert.ok(claimFrom !== undefined);
            response.writer_generation = 4;
            response.ownership = { valid_from: new Date(claimFrom).toISOString(), valid_until: new Date(claimFrom + 7 * 86400000).toISOString(),
              server_epoch: 4, current: true };
          }
          await route.fulfill({ status: 200, json: response });
        } else if (path.endsWith('/windows/batch')) {
          if (body.receipt_only) {
            assert.deepEqual(body.windows, [snapshot]);
            receipts++;
            if (scenario === 'unknown') { await route.abort(); return; }
            const confirmed = { ...snapshot, payload_hash: digest, revision: 1, rebase_at: null };
            const ack = { ...snapshot, index: 0, payload_hash: digest,
              status: scenario === 'missing' ? 'stale' : 'duplicate',
              code: scenario === 'missing' ? 'stale_epoch' : 'same_payload',
              confirmed: scenario === 'missing' ? null : confirmed };
            await route.fulfill({ status: 200, json: { protocol_version: 1, items: [ack] } });
          } else {
            const row = body.windows[0], hash = createHash('sha256').update(canonical(row)).digest('hex');
            fresh++;
            const confirmed = { writer_id: row.writer_id, writer_generation: row.writer_generation, server_epoch: row.server_epoch,
              seq: row.seq, payload_hash: hash, revision: row.seq, stats: row.stats, client_final: row.client_final,
              rebase_at: new Date(claimFrom).toISOString() };
            const ack = { ...row, index: 0, payload_hash: hash, status: 'committed', code: 'committed',
              confirmed, confirmed_contribution: confirmed };
            await route.fulfill({ status: 200, json: { protocol_version: 1, items: [ack] } });
          }
        } else assert.fail('Unexpected endpoint ' + path);
      } catch (error) { errors.push(String(error)); await route.abort().catch(() => {}); }
    });
    const page = await context.newPage();
    await page.clock.install({ time: new Date(start) });
    await page.clock.pauseAt(new Date(start));
    await page.goto(fixture.href);
    await page.evaluate(({ snapshot, scenario, start }) =>
      window.windowFixture.seedLegacy(snapshot, scenario === 'dirty', scenario !== 'dirty', scenario === 'active-lease' ? start + 20_000 : undefined),
      { snapshot, scenario, start });
    await page.bringToFront();
    await page.locator('#start').click();
    for (let tick = 0; tick < (scenario === 'unknown' ? 100 : 10); tick++) {
      await page.clock.runFor(5000);
      await delay(50);
      const state = await page.evaluate(() => window.windowFixture.inspect());
      if (scenario === 'active-lease' && tick < 3) assert.equal(claims, 0);
      if (state?.ready) break;
    }
    const state = await page.evaluate(() => window.windowFixture.inspect());
    const old = await page.evaluate(() => window.windowFixture.inspectLegacy());
    const draft = old.windows['2026-11-27/37'];
    assert.ok(probes > 0);
    assert.equal(claims, 1);
    assert.equal(state.ready, true);
    if (scenario === 'confirmed' || scenario === 'active-lease') {
      assert.equal(receipts, 1);
      assert.equal(draft.pending, undefined);
      assert.equal(draft.confirmed.status, 'duplicate');
      assert.equal(state.partition.legacyBridge.decision, 'settled');
    } else {
      assert.ok(state.losses.includes('epoch_rebase_required'));
      assert.equal(state.partition.legacyBridge.decision, 'retained_unconfirmed');
      if (scenario === 'dirty') { assert.equal(receipts, 0); assert.equal(draft.dirty, true); }
      else {
        assert.equal(receipts, scenario === 'unknown' ? 7 : 1);
        assert.ok(draft.pending?.quarantine);
        if (scenario === 'unknown') assert.equal(draft.pending.attempts, 8);
      }
    }
    const waitForAck = async minSeq => {
      for (let attempt = 0; attempt < 100; attempt++) {
        const current = await page.evaluate(() => window.windowFixture.inspect());
        if (Object.values(current?.partition?.windows ?? {}).some(draft =>
          draft.confirmed?.status === 'committed' && draft.confirmed.seq >= minSeq && !draft.pending)) return;
        await delay(20);
      }
      assert.fail(scenario + ': no settled R2 ACK for seq >= ' + minSeq);
    };
    for (let tick = 0; tick < 14; tick++) { await page.clock.runFor(5000); await delay(30); }
    assert.ok(fresh >= 1, scenario + ': no new R2 request');
    await waitForAck(1);
    await page.reload();
    await page.bringToFront();
    await page.locator('#start').click();
    for (let tick = 0; tick < 14; tick++) { await page.clock.runFor(5000); await delay(30); }
    assert.ok(fresh >= 2, scenario + ': no R2 request after reload');
    await waitForAck(2);
    const afterReload = await page.evaluate(() => window.windowFixture.inspectLegacy());
    if (scenario === 'dirty') assert.equal(afterReload.windows['2026-11-27/37'].dirty, true);
    if (scenario === 'missing' || scenario === 'unknown') assert.ok(afterReload.windows['2026-11-27/37'].pending?.quarantine);
    assert.deepEqual(errors, []);
    await context.close();
  }
  console.log('R1 bridge browser scenarios PASS');
} finally { await browser.close(); }
