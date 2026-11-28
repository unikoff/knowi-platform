import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { createRequire } from 'node:module';
import { setTimeout as delay } from 'node:timers/promises';

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.CORP604_PLAYWRIGHT_MODULE ?? 'playwright');
const fixture = new URL('/src/features/analytics-tracker/windows-fixture.html?ownership=1&v2=0', process.argv[2] ?? 'http://127.0.0.1:5514');
assert.equal(fixture.hostname, '127.0.0.1');
const start = Date.parse('2026-11-27T06:00:00.000Z');
const subject = 'c3333333-3333-4333-8333-333333333333';
function canonical(value) {
  if (Array.isArray(value)) return '[' + value.map(canonical).join(',') + ']';
  if (value && typeof value === 'object') return '{' + Object.keys(value).sort().map(key =>
    JSON.stringify(key) + ':' + canonical(value[key])).join(',') + '}';
  return JSON.stringify(value);
}
async function waitFor(read, test) {
  let value;
  for (let tick = 0; tick < 250; tick++) {
    value = await read();
    if (test(value)) return value;
    await delay(20);
  }
  assert.fail('Timed out: ' + JSON.stringify(value));
}
const browser = await chromium.launch({ channel: 'chromium' });
const owners = new Map(), receipts = new Map(), errors = [];
let current, generation = 0, total = 0, revision = 0, lost = false, stale = 0;
async function routeRequest(route) {
  try {
    const req = route.request(), path = new URL(req.url()).pathname, body = req.postDataJSON();
    const now = await req.frame().page().evaluate(() => Date.now());
    if (path.endsWith('/windows/grant')) {
      const response = { protocol_version: 1, writer_id: body.writer_id, writer_generation: body.writer_generation,
        subject_ref: subject, grant: 'synthetic', server_time: new Date(now).toISOString(),
        expires_at: new Date(now + 300_000).toISOString() };
      if (body.ownership) response.ownership_server_time = new Date(now).toISOString();
          if (body.ownership === 'probe') response.ownership_ready = true;
      if (body.ownership === 'claim') {
        let owner = owners.get(body.writer_id);
        if (!owner) {
          generation++;
          owner = { generation, from: now, until: now + 7 * 86_400_000 };
          owners.set(body.writer_id, owner);
          current = body.writer_id;
        }
        response.writer_generation = owner.generation;
        response.ownership = { valid_from: new Date(owner.from).toISOString(), valid_until: new Date(owner.until).toISOString(),
          server_epoch: owner.generation, current: current === body.writer_id };
      }
      if (body.ownership === 'renew') {
        const owner = owners.get(body.writer_id);
        assert.ok(owner);
        assert.equal(body.writer_generation, owner.generation);
        response.ownership = { valid_from: new Date(owner.from).toISOString(), valid_until: new Date(owner.until).toISOString(),
          server_epoch: owner.generation, current: current === body.writer_id };
      }
      await route.fulfill({ status: 200, json: response });
    } else if (path.endsWith('/windows/batch')) {
      const snap = body.windows[0], digest = createHash('sha256').update(canonical(snap)).digest('hex');
      const key = snap.writer_id + '/' + snap.seq;
      const prior = receipts.get(key);
      if (prior) {
        assert.equal(prior.digest, digest);
        const ack = { ...prior.ack, status: 'duplicate', code: 'same_payload' };
        await route.fulfill({ status: 200, json: { protocol_version: 1, items: [ack] } });
        return;
      }
      if (snap.writer_id !== current) {
        stale++;
        const ack = { ...snap, index: 0, payload_hash: digest, status: 'stale', code: 'stale_epoch', confirmed: null };
        await route.fulfill({ status: 200, json: { protocol_version: 1, items: [ack] } });
        return;
      }
      const owner = owners.get(snap.writer_id);
      assert.ok(Date.parse(snap.active_from) >= owner.from && Date.parse(snap.active_through) <= owner.until);
      const own = snap.stats.reduce((sum, stat) => sum + stat.active_ms, 0);
      total += own;
      revision++;
      const receipt = { writer_id: snap.writer_id, writer_generation: snap.writer_generation, server_epoch: snap.server_epoch,
        seq: snap.seq, payload_hash: digest, revision, stats: snap.stats, client_final: snap.client_final,
        rebase_at: new Date(owner.from).toISOString() };
      const aggregate = { ...receipt, stats: [{ ...snap.stats[0], active_ms: total }] };
      const ack = { ...snap, index: 0, payload_hash: digest, status: 'committed', code: 'committed',
        confirmed_contribution: receipt, confirmed: aggregate };
      receipts.set(key, { digest, ack });
      if (!lost) { lost = true; await route.abort(); }
      else await route.fulfill({ status: 200, json: { protocol_version: 1, items: [ack] } });
    } else assert.fail('Unexpected path ' + path);
  } catch (error) { errors.push(String(error)); await route.abort().catch(() => {}); }
}
try {
  const aContext = await browser.newContext(), bContext = await browser.newContext();
  await aContext.route('**/api/analytics/**', routeRequest);
  await bContext.route('**/api/analytics/**', routeRequest);
  const a = await aContext.newPage();
  await a.clock.install({ time: new Date(start) });
  await a.clock.pauseAt(new Date(start));
  await a.goto(fixture.href);
  await a.bringToFront();
  await a.locator('#start').click();
  await waitFor(() => a.evaluate(() => window.windowFixture.inspect()), value => value?.ready);
  for (let i = 0; i < 12; i++) { await a.clock.runFor(5000); await delay(25); }
  await waitFor(() => receipts.size, value => value === 1);
  assert.equal(total, 60_000);
  const background = await aContext.newPage();
  await background.goto('about:blank');
  await background.bringToFront();

  const b = await bContext.newPage();
  await b.clock.install({ time: new Date(start + 60_000) });
  await b.clock.pauseAt(new Date(start + 60_000));
  await b.goto(fixture.href);
  await b.bringToFront();
  await b.locator('#start').click();
  await waitFor(() => b.evaluate(() => window.windowFixture.inspect()), value => value?.ready);
  assert.equal(owners.size, 2);
  for (let i = 0; i < 4; i++) { await a.clock.runFor(5000); await delay(25); }
  const recovered = await waitFor(() => a.evaluate(() => window.windowFixture.inspect()), state =>
    Object.values(state?.partition?.windows ?? {}).some(draft => draft.confirmed?.status === 'duplicate' && !draft.pending));
  assert.equal(total, 60_000);
  assert.equal(Object.values(recovered.partition.windows)[0].confirmed.status, 'duplicate');

  await b.bringToFront();
  for (let i = 0; i < 12; i++) { await b.clock.runFor(5000); await delay(25); }
  const bState = await waitFor(() => b.evaluate(() => window.windowFixture.inspect()), state =>
    Object.values(state?.partition?.windows ?? {}).some(draft => draft.confirmed?.confirmed?.stats?.[0]?.active_ms === 120_000));
  assert.equal(total, 120_000);
  const bAck = Object.values(bState.partition.windows)[0].confirmed;
  assert.equal(bAck.confirmed_contribution.stats[0].active_ms, 60_000);
  assert.equal(bAck.confirmed.stats[0].active_ms, 120_000);

  for (let i = 0; i < 8; i++) { await a.clock.runFor(5000); await delay(25); }
  await a.bringToFront();
  for (let i = 0; i < 13; i++) { await a.clock.runFor(5000); await delay(25); }
  const fenced = await waitFor(() => a.evaluate(() => window.windowFixture.inspect()), state =>
    state?.losses.includes('writer_conflict') || Object.values(state?.partition?.windows ?? {}).some(draft => draft.reason === 'epoch_rebase_required'));
  assert.ok(stale > 0);
  assert.equal(total, 120_000);
  assert.ok(Object.values(fenced.partition.windows).some(draft => draft.pending?.quarantine));
  assert.deepEqual(errors, []);
  console.log('two-writer lost-ACK/fencing browser scenario PASS');
} finally { await browser.close(); }
