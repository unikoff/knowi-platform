import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import test from 'node:test';
import ts from 'typescript';

const require = createRequire(import.meta.url);
function load(name, imports = {}) {
  const source = readFileSync(new URL(name, import.meta.url), 'utf8');
  const js = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  }).outputText;
  const module = { exports: {} };
  new Function('require', 'module', 'exports', js)(id => imports[id] ?? require(id), module, module.exports);
  return module.exports;
}

const windows = load('./windows.ts');
const { backoff, checkWindowAck, snapshotHash, splitWindowSpan } = windows;
const { emitWindowAckWitness } = load('./windows-witness.ts', { './windows': windows });
const { claimSend, emptyPartition, ownedPartition, reconcileOwnership, settleSend, updateLease, WindowOutbox, WindowStorageError } = load('./windows-outbox.ts', { './windows': windows });
const legacyTransport = load('./transport.ts');
const { ServerClock } = legacyTransport;
const { WindowAccountChanged, WindowHttpError, WindowTransport } =
  load('./windows-transport.ts', { './windows': windows, './transport': legacyTransport });
const expected = JSON.parse(readFileSync(new URL('./windows.expected.json', import.meta.url), 'utf8'));
const contract = JSON.parse(readFileSync(new URL('../../../../../services/analytics/contracts/fixtures/windows-v1/scenarios.json', import.meta.url), 'utf8'));
const subject = contract.student_id;
const writer = { writer_id: contract.grants.A.writer_id, writer_generation: 1 };
const theory = { position: expected.boundaries.context, catalogVersion: 'backend-v1' };

test('604-Б matches the independent quarter-hour and Moscow midnight boundaries', () => {
  const rows = expected.boundaries.intervals.flatMap(({ start, end }) =>
    splitWindowSpan({ start: Date.parse(start), end: Date.parse(end), context: theory }));
  assert.deepEqual(rows.map(row => ({
    activity_date: row.activity_date, slot_no: row.slot_no, active_ms: row.end - row.start,
  })), expected.boundaries.windows);
});

test('604-А produces one cumulative snapshot and retries the immutable body after a lost ACK', async () => {
  const partition = emptyPartition(subject, writer);
  const start = Date.parse(expected.five_tabs.start);
  for (const step of expected.five_tabs.steps) {
    const { tool_id, course_id, lesson_id } = step;
    const spanStart = start + step.start_offset_ms;
    const end = spanStart + step.duration_ms;
    const context = { position: { tool_id, course_id, lesson_id }, catalogVersion: lesson_id ? 'backend-v1' : undefined };
    // Checkpoints extend the lease, then release at the same switching boundary.
    for (let cursor = spanStart; cursor < end; cursor += 5000) {
      const cut = Math.min(cursor + 5000, end);
      const result = updateLease(partition, String(step.tab), cut, spanStart, [{ start: cursor, end: cut, context }], cut === end);
      assert.equal(result.consumed, true);
    }
  }
  const now = Date.parse(expected.five_tabs.leave_focus_at);
  const first = claimSend(partition, now, false);
  assert.ok(first);
  assert.equal(first.key, '2026-11-27/41');
  assert.deepEqual(first.pending.snapshot.stats, windows.sortStats(expected.five_tabs.windows[0].stats));
  const digest = await snapshotHash(first.pending.snapshot);
  settleSend(partition, first, { kind: 'retry', reason: 'v3_unconfirmed' }, now + 1000);
  assert.equal(claimSend(partition, now + 999, false), null);
  const replay = claimSend(partition, now + 1000, false);
  assert.equal(replay.pending.body, first.pending.body);
  assert.equal(replay.pending.snapshot.seq, first.pending.snapshot.seq);
  const snapshot = replay.pending.snapshot;
  const ack = {
    ...snapshot, index: 0, payload_hash: digest, status: 'duplicate', code: 'same_payload',
    confirmed: { ...snapshot, payload_hash: digest, revision: 1, rebase_at: null },
  };
  const outcome = checkWindowAck({ protocol_version: 1, items: [ack] }, snapshot, digest);
  assert.equal(outcome.kind, 'accepted');
  settleSend(partition, replay, outcome, now + 1000);
  assert.equal(partition.windows[first.key].pending, undefined);
  assert.equal(partition.windows[first.key].confirmed.confirmed.revision, 1);
  assert.equal(claimSend(partition, now + 61_000, false), null);
});

test('matches contract digests and removes only the ACK for the exact index, key and version', async () => {
  const fixture = contract.cases['602-Е'], snapshot = fixture.offline_body.windows[0];
  const digest = await snapshotHash(snapshot);
  assert.equal(digest, fixture.correct_ack.payload_hash);
  const check = ack => checkWindowAck({ protocol_version: 1, items: [ack] }, snapshot, digest);
  assert.equal(check(fixture.correct_ack).kind, 'accepted');
  assert.equal(check(fixture.foreign_ack).kind, 'retry');
  assert.equal(check({ ...fixture.correct_ack, index: 1 }).kind, 'retry');
  assert.equal(check({ ...fixture.correct_ack, writer_id: contract.grants.B.writer_id }).kind, 'retry');
  assert.equal(check({ ...fixture.correct_ack, server_epoch: snapshot.server_epoch + 1 }).kind, 'retry');
  assert.equal(check({ ...fixture.correct_ack, seq: snapshot.seq + 1 }).kind, 'retry');
  assert.equal(check({ ...fixture.correct_ack, payload_hash: 'a'.repeat(64) }).kind, 'retry');
  assert.equal(check({ ...fixture.correct_ack, confirmed: null }).kind, 'retry');
  assert.equal(check(fixture.pending_ack).reason, 'writer_conflict');
  assert.equal(check({ ...fixture.correct_ack, status: 'stale', code: 'stale_epoch' }).reason, 'epoch_rebase_required');
  assert.equal(await snapshotHash(contract.cases['602-А'].batch.windows[0]), contract.cases['602-А'].expected.digest);
});

test('lease fencing prevents overlap and marks time lost when a crashed leader misses lease expiry', () => {
  const partition = emptyPartition(subject, writer);
  const start = Date.parse(expected.five_tabs.start);
  const span = (before, after) => ({ start: start + before, end: start + after, context: theory });
  updateLease(partition, 'first', start + 5000, start, [span(0, 5000)], false);
  assert.deepEqual(updateLease(partition, 'second', start + 6000, start + 4000, [span(4000, 6000)], false),
    { owned: false, consumed: false });
  updateLease(partition, 'first', start + 6000, start, [span(5000, 6000)], true);
  updateLease(partition, 'second', start + 8000, start + 4000, [span(4000, 8000)], false);
  assert.equal(partition.windows['2026-11-27/41'].stats[0].active_ms, 8000);
  updateLease(partition, 'third', start + 24_000, start + 10_000, [span(10_000, 24_000)], false);
  assert.ok(partition.reasons.includes('lease_lost'));
  assert.equal(partition.windows['2026-11-27/41'].stats[0].active_ms, 8000);
  updateLease(partition, 'third', start + 29_000, start + 24_000, [span(24_000, 29_000)], false);
  assert.equal(partition.windows['2026-11-27/41'].stats[0].active_ms, 13_000);
});

test('a hidden sender cannot stage a new snapshot ahead of the active lease checkpoint', () => {
  const partition = emptyPartition(subject, writer);
  const start = Date.parse(expected.five_tabs.start);
  for (let offset = 0; offset < 55_000; offset += 5000) {
    updateLease(partition, 'active', start + offset + 5000, start, [
      { start: start + offset, end: start + offset + 5000, context: theory },
    ], false);
  }
  const boundary = start + 60_000;
  assert.equal(claimSend(partition, boundary, false, 'hidden'), null);
  updateLease(partition, 'active', boundary, start,
    [{ start: boundary - 5000, end: boundary, context: theory }], false);
  assert.equal(claimSend(partition, boundary, false, 'active').pending.snapshot.stats[0].active_ms, 60_000);
});

test('the first minute waits for its durable tail when a no-op flush lands between heartbeats', () => {
  const partition = emptyPartition(subject, writer);
  const start = Date.parse(expected.five_tabs.start);
  let last = start;
  for (let at = start + 4500; at <= start + 59_500; at += 5000) {
    updateLease(partition, 'focused', at, start, [{ start: last, end: at, context: theory }], false);
    last = at;
  }
  const boundary = start + 60_000;
  assert.equal(partition.cursor, start + 59_500);
  assert.equal(claimSend(partition, boundary, false, 'focused'), null);
  updateLease(partition, 'focused', boundary, start, [{ start: last, end: boundary, context: theory }], true);
  const dispatch = claimSend(partition, boundary, false, 'focused');
  assert.equal(dispatch.pending.snapshot.seq, 1);
  assert.equal(dispatch.pending.snapshot.stats[0].active_ms, 60_000);
});

test('window finalization keeps client-final seq and stops sending unchanged confirmed snapshots', async () => {
  const partition = emptyPartition(subject, writer);
  const end = Date.parse('2026-11-27T10:15:00+03:00');
  updateLease(partition, 'one', end, end - 10_000, [{ start: end - 10_000, end, context: theory }], true);
  const send = claimSend(partition, end, false);
  assert.equal(send.pending.snapshot.client_final, true);
  const digest = await snapshotHash(send.pending.snapshot);
  const ack = {
    ...send.pending.snapshot, index: 0, payload_hash: digest, status: 'committed', code: 'committed',
    confirmed: { ...send.pending.snapshot, payload_hash: digest, revision: 1, rebase_at: null },
  };
  settleSend(partition, send, checkWindowAck({ protocol_version: 1, items: [ack] }, send.pending.snapshot, digest), end);
  assert.equal(partition.windows[send.key].clientFinalSeq, send.pending.snapshot.seq);
  assert.equal(claimSend(partition, end + 60_000, false), null);
});

test('offline defers the body and retries honor server delay and bounded attempts', () => {
  const partition = emptyPartition(subject, writer);
  const start = Date.parse(expected.five_tabs.start);
  updateLease(partition, 'one', start + 5000, start, [{ start, end: start + 5000, context: theory }], true);
  let now = start + 60_000;
  assert.equal(claimSend(partition, now, true), null);
  const exact = claimSend(partition, now, false);
  let current = exact;
  for (let attempt = 1; attempt <= 8; attempt++) {
    assert.equal(current.pending.body, exact.pending.body);
    assert.equal(current.pending.attempts, attempt);
    const next = now + backoff(attempt, 1, 90_000);
    settleSend(partition, current, { kind: 'retry', reason: 'v3_unconfirmed' }, next);
    assert.equal(claimSend(partition, next - 1, false), null);
    now = next;
    current = claimSend(partition, now, false);
  }
  assert.equal(current, null);
  assert.equal(partition.windows[exact.key].pending.quarantine, 'retry_exhausted');
});

test('trusted projection uses server UTC and rejects wall jumps', () => {
  let stamp = { mono: 0, wall: 100 };
  const clock = new ServerClock({ now: () => stamp, uuid: () => '', random: () => 0 });
  assert.equal(clock.projectSample(stamp), null);
  const server = Date.parse(expected.five_tabs.start);
  assert.equal(clock.sync(server, stamp, stamp, server + 300_000), true);
  const first = stamp;
  stamp = { mono: 15000, wall: 15100 };
  assert.equal(clock.projectSample(first), server);
  assert.equal(clock.projectSample(stamp), server + 15000);
  stamp = { mono: 16000, wall: 20000 };
  assert.equal(clock.projectSample(stamp), null);
});

test('602-Е preserves the persisted E1/seq4 body across reload and a foreign ACK', async () => {
  const fixture = contract.cases['602-Е'];
  const snapshot = fixture.offline_body.windows[0];
  const now = Date.parse(contract.clock);
  const partition = emptyPartition(subject, writer);
  const key = windows.windowId(snapshot);
  partition.windows[key] = {
    key: { activity_date: snapshot.activity_date, slot_no: snapshot.slot_no },
    stats: snapshot.stats, versions: snapshot.catalog_versions, seq: snapshot.seq - 1, nextDue: now, dirty: true,
  };
  const committedThenLost = claimSend(partition, now, false);
  const restored = structuredClone(partition);
  const replayTime = committedThenLost.pending.nextAt;
  const replay = claimSend(restored, replayTime, false);
  assert.deepEqual(replay.pending.snapshot, snapshot);
  assert.equal(replay.pending.body, committedThenLost.pending.body);
  const digest = await snapshotHash(snapshot);
  const foreign = checkWindowAck({ protocol_version: 1, items: [fixture.foreign_ack] }, snapshot, digest);
  settleSend(restored, replay, foreign, replayTime + 5000);
  assert.equal(restored.windows[key].pending.body, committedThenLost.pending.body);
  const retry = claimSend(restored, replayTime + 5000, false);
  const confirmed = checkWindowAck({ protocol_version: 1, items: [fixture.correct_ack] }, snapshot, digest);
  settleSend(restored, retry, confirmed, replayTime + 5000);
  assert.equal(restored.windows[key].pending, undefined);
  assert.deepEqual(restored.windows[key].confirmed, fixture.correct_ack);
  assert.deepEqual(restored.reasons, []);
});

test('604-Г quarantines stale epochs while retaining old receipts and the unconfirmed tail', async () => {
  const fixture = contract.cases['602-Е'];
  const partition = emptyPartition(subject, writer);
  const snapshot = fixture.offline_body.windows[0];
  const key = windows.windowId(snapshot), now = Date.parse(contract.clock);
  partition.windows[key] = {
    key: { activity_date: snapshot.activity_date, slot_no: snapshot.slot_no },
    stats: structuredClone(snapshot.stats), versions: snapshot.catalog_versions, seq: snapshot.seq, confirmed: fixture.correct_ack,
    nextDue: now + 30_000, dirty: false,
  };
  for (let offset = 0; offset < 30_000; offset += 5000) {
    updateLease(partition, 'leader', now + offset + 5000, now,
      [{ start: now + offset, end: now + offset + 5000, context: theory }], offset === 25_000);
  }
  updateLease(partition, 'successor', now + 30_000, now + 30_000, [], false);
  const send = claimSend(partition, now + 30_000, false, 'successor');
  assert.equal(send.pending.snapshot.seq, 5);
  assert.equal(send.pending.snapshot.stats[0].active_ms, 510_000);
  const digest = await snapshotHash(send.pending.snapshot);
  const stale = { ...fixture.correct_ack, seq: 5, payload_hash: digest, status: 'stale', code: 'stale_epoch',
    confirmed: { ...fixture.correct_ack.confirmed, server_epoch: 2, seq: null, payload_hash: null,
      revision: 2, stats: fixture.repair_stats, rebase_at: new Date(now).toISOString() } };
  const outcome = checkWindowAck({ protocol_version: 1, items: [stale] }, send.pending.snapshot, digest);
  settleSend(partition, send, outcome, now + 30_000);
  assert.equal(partition.windows[key].pending.quarantine, 'epoch_rebase_required');
  assert.equal(partition.windows[key].pending.snapshot.stats[0].active_ms, 510_000);
  assert.equal(partition.windows[key].confirmed.confirmed.revision, 1);
  assert.equal(claimSend(partition, now + 61_000, false, 'successor'), null);
});

test('604-Д does not reuse grants from a different or canceled lifecycle', async () => {
  const source = { now: () => ({ wall: Date.parse(contract.clock), mono: 0 }), uuid: () => writer.writer_id, random: () => 1 };
  const reply = subject_ref => new Response(JSON.stringify({ protocol_version: 1, ...writer, grant: 'synthetic',
    subject_ref, server_time: contract.clock, expires_at: new Date(source.now().wall + 300_000).toISOString() }));
  let release;
  const fetcher = () => new Promise(resolve => { release = resolve; });
  const transport = new WindowTransport(source, subject, fetcher);
  const lifecycle = new AbortController();
  const canceled = transport.authorize(writer, lifecycle.signal);
  lifecycle.abort();
  release(reply(subject));
  await assert.rejects(canceled);
  assert.equal(transport.hasGrant(), false);

  const wrong = new WindowTransport(source, subject, async () => reply(contract.other_lifecycle));
  await assert.rejects(wrong.authorize(writer, new AbortController().signal), WindowAccountChanged);
  assert.equal(wrong.hasGrant(), false);
});

test('604-Д sends credentialed windows and parses server Retry-After and capability off', async () => {
  const source = { now: () => ({ wall: Date.parse(contract.clock), mono: 0 }), uuid: () => writer.writer_id, random: () => 1 };
  const lifecycle = new AbortController();
  const responses = [
    new Response(JSON.stringify({ ...writer, protocol_version: 1, grant: 'synthetic', subject_ref: subject,
      server_time: contract.clock, expires_at: new Date(source.now().wall + 300_000).toISOString() })),
    new Response(JSON.stringify({ code: 'rate_limited' }), { status: 429, headers: { 'Retry-After': '20' } }),
    new Response(JSON.stringify({ code: 'capability_off' }), { status: 404 }),
  ];
  const calls = [];
  const transport = new WindowTransport(source, subject, async (path, init) => {
    calls.push({ path, init });
    return responses.shift();
  }, '/test-http-errors');
  await transport.authorize(writer, lifecycle.signal);
  const body = JSON.stringify(contract.cases['602-Е'].offline_body);
  await assert.rejects(transport.send(body, lifecycle.signal, false), error =>
    error instanceof WindowHttpError && error.status === 429 && error.retryAfter === 20_000);
  await assert.rejects(transport.send(body, lifecycle.signal, true), error => error.unsupported);
  assert.deepEqual(calls.map(({ path, init }) => [path, init.credentials, init.keepalive]), [
    ['/test-http-errors/api/analytics/windows/grant', 'include', undefined],
    ['/test-http-errors/api/analytics/windows/batch', 'include', false],
    ['/test-http-errors/api/analytics/windows/batch', 'include', true],
  ]);
  assert.ok(calls.slice(1).every(({ init }) => init.body === body && init.headers.Authorization === 'Bearer synthetic'));
});

test('a legacy 405 on the v3 grant keeps the status and terminates unsupported POST', async () => {
  const source = { now: () => ({ wall: Date.parse(contract.clock), mono: 0 }), uuid: () => writer.writer_id, random: () => 1 };
  for (const [allow, unsupported] of [['GET', true], ['GET, POST', false], [undefined, true]]) {
    const transport = new WindowTransport(source, subject, async () => new Response(
      JSON.stringify({ detail: 'Method Not Allowed' }), { status: 405, headers: allow ? { Allow: allow } : undefined },
    ), '/test-405-' + String(allow));
    await assert.rejects(transport.authorize(writer, new AbortController().signal), error => error instanceof WindowHttpError &&
      error.status === 405 && error.allow === (allow ?? null) && error.unsupported === unsupported);
  }
});

test('terminal document capability survives a second controller and resets at a new endpoint or document', async () => {
  const source = { now: () => ({ wall: Date.parse(contract.clock), mono: 0 }), uuid: () => writer.writer_id, random: () => 1 };
  const options = new AbortController();
  let calls = 0;
  const off = async () => { calls++; return new Response(JSON.stringify({ code: 'capability_off' }), { status: 404 }); };
  const first = new WindowTransport(source, subject, off, '/test-remount');
  await assert.rejects(first.authorize(writer, options.signal), error => error.status === 404);
  const replacement = new WindowTransport(source, subject, off, '/test-remount');
  assert.equal(replacement.unsupportedCapability, true);
  await assert.rejects(replacement.authorize(writer, options.signal), error => error.status === 404);
  assert.equal(calls, 1);

  const anotherEndpoint = new WindowTransport(source, subject, off, '/test-other-endpoint');
  assert.equal(anotherEndpoint.unsupportedCapability, false);
  const { WindowTransport: NewDocumentTransport } = load('./windows-transport.ts',
    { './windows': windows, './transport': legacyTransport });
  const reloaded = new NewDocumentTransport(source, subject, off, '/test-remount');
  assert.equal(reloaded.unsupportedCapability, false);
  await assert.rejects(reloaded.authorize(writer, options.signal), error => error.status === 404);
  assert.equal(calls, 2);
});

test('604-Д carries one 401 refresh through storage and quarantines expired or denied state', async () => {
  const noStorage = new WindowOutbox(() => { throw new DOMException('disabled', 'SecurityError'); });
  await assert.rejects(noStorage.transact(() => ({ result: null })), WindowStorageError);
  const fixture = contract.cases['602-Е'];
  const partition = emptyPartition(subject, writer);
  const snapshot = fixture.offline_body.windows[0], key = windows.windowId(snapshot);
  const now = Date.parse(contract.clock);
  partition.windows[key] = { key: { activity_date: snapshot.activity_date, slot_no: snapshot.slot_no }, stats: snapshot.stats, versions: snapshot.catalog_versions,
    seq: snapshot.seq - 1, nextDue: now, dirty: true };
  const first = claimSend(partition, now, false);
  settleSend(partition, first, { kind: 'retry', reason: 'v3_unconfirmed', authRefresh: true }, now + 1000);
  const restored = structuredClone(partition);
  const second = claimSend(restored, now + 1000, false);
  assert.equal(second.pending.reauth, true);
  settleSend(restored, second, { kind: 'quarantine', reason: 'v3_unconfirmed' }, now + 1000);
  assert.equal(claimSend(restored, now + 60_000, false), null);
  const dropAt = windows.windowEnd(snapshot) + windows.OUTBOX_AGE + 1;
  assert.equal(claimSend(restored, dropAt, false), null);
  assert.deepEqual(restored.windows, {});
  assert.ok(restored.reasons.includes('expired'));
});


test('operator witness requires accepted exact settled ACK and contains only matching digests', async () => {
  const fixture = contract.cases['602-Е'], snapshot = fixture.offline_body.windows[0];
  const digest = await snapshotHash(snapshot);
  const accepted = checkWindowAck({ protocol_version: 1, items: [fixture.correct_ack] }, snapshot, digest);
  const pending = checkWindowAck({ protocol_version: 1, items: [fixture.pending_ack] }, snapshot, digest);
  const rejected = checkWindowAck({ protocol_version: 1, items: [{
    ...fixture.correct_ack, status: 'rejected', code: 'course_forbidden', confirmed: null,
  }] }, snapshot, digest);
  const messages = [];
  const log = line => messages.push(line);
  await emitWindowAckWitness('', subject, accepted, true, log);
  await emitWindowAckWitness('?corp598_witness=1', subject, accepted, false, log);
  await emitWindowAckWitness('?corp598_witness=1', subject, pending, true, log);
  await emitWindowAckWitness('?corp598_witness=1', subject, rejected, true, log);
  assert.deepEqual(messages, []);
  let digestCalls = 0;
  const quiet = load('./windows-witness.ts', { './windows': {
    ...windows, sha256: async () => { digestCalls += 1; return ''; },
  } }).emitWindowAckWitness;
  await quiet('', subject, accepted, true, log);
  await quiet('?corp598_witness=1', subject, accepted, false, log);
  await quiet('?corp598_witness=1', subject, pending, true, log);
  assert.equal(digestCalls, 0);

  const partition = emptyPartition(subject, writer);
  const now = Date.parse(expected.five_tabs.start);
  updateLease(partition, 'tab', now + 1000, now, [{ start: now, end: now + 1000, context: theory }], true);
  const claim = claimSend(partition, now + 60_000, false);
  assert.ok(claim);
  const stale = { ...claim, pending: { ...claim.pending, attempts: claim.pending.attempts + 1 } };
  assert.equal(settleSend(partition, stale, accepted, now + 2000), false);
  // An accepted response may only be logged when the matching claim settled.
  const actualDigest = await snapshotHash(claim.pending.snapshot);
  const row = claim.pending.snapshot;
  const ack = { ...row, index: 0, payload_hash: actualDigest, status: 'committed', code: 'committed',
    confirmed: { ...row, payload_hash: actualDigest, revision: 1, rebase_at: null } };
  const outcome = checkWindowAck({ protocol_version: 1, items: [ack] }, row, actualDigest);
  assert.equal(settleSend(partition, claim, outcome, now + 2000), true);
  assert.equal(partition.windows[claim.key].pending, undefined);
  await emitWindowAckWitness('?corp598_witness=1', subject, outcome, true, log);
  assert.equal(messages.length, 1);
  assert.ok(messages[0].startsWith('CORP-598 ACK '));
  const receipt = JSON.parse(messages[0].slice('CORP-598 ACK '.length));
  const hash = value => createHash('sha256').update(value).digest('hex');
  const canonical = value => Array.isArray(value) ? '[' + value.map(canonical).join(',') + ']' :
    value && typeof value === 'object' ? '{' + Object.keys(value).sort().map(key =>
      JSON.stringify(key) + ':' + canonical(value[key])).join(',') + '}' : JSON.stringify(value);
  assert.equal(receipt.schema, 'corp598-ack-v1');
  assert.ok(Number.isFinite(Date.parse(receipt.observed_at)));
  assert.equal(receipt.subject_digest, hash('CORP-598/607.V/' + subject.toLowerCase()));
  assert.equal(receipt.writer_digest, hash('CORP-598/writer/' + row.writer_id.toLowerCase()));
  assert.equal(receipt.stats_digest, hash(canonical(ack.confirmed.stats)));
  assert.equal(receipt.payload_hash, actualDigest);
  assert.equal(receipt.revision, 1);
  assert.equal(receipt.status, 'committed');
  assert.equal(receipt.code, 'committed');
  assert.equal(messages[0].includes(subject), false);
  assert.equal(messages[0].includes(row.writer_id), false);
  assert.equal(messages[0].includes('stats":'), false);
  await emitWindowAckWitness('?corp598_witness=1', subject, outcome, true, () => { throw new Error('log failure'); });
});


test('opt-in receipt keeps ordered bounded ACKs and clears on stop', async () => {
  const delayed = [];
  const { createWindowReceipt } = load('./windows-receipt.ts', { './windows': {
    ...windows, sha256: value => value.startsWith('CORP-598/receipt/v2/')
      ? new Promise((resolve, reject) => delayed.push({ resolve, reject })) : windows.sha256(value),
  } });
  class Element {
    constructor() { this.children = []; this.style = {}; this.textContent = ''; this.removed = false; }
    setAttribute() {}
    append(...children) { this.children.push(...children); }
    remove() { this.removed = true; }
  }
  const body = new Element();
  const win = { location: { search: '' }, document: { body, createElement: () => new Element() } };
  assert.equal(createWindowReceipt(win), undefined);
  assert.equal(body.children.length, 0);
  win.location.search = '?corp598_witness=1';
  const receipt = createWindowReceipt(win);
  const panel = body.children[0], content = panel.children[1];
  const read = () => JSON.parse(content.textContent);
  assert.equal(read().requests, undefined);
  const utc = '2026-11-27T06:00:00.500Z';
  receipt.observeRequest({ kind: 'ownership_probe', status: 200, observed_at: utc, ready: true,
    ownership_server_time: utc, url: '/private', token: 'secret', subject });
  receipt.observeRequest({ kind: 'presence', status: 204, observed_at: utc, ready: true, body: subject });
  assert.deepEqual(read().requests, {
    ownership_probe: { status: 200, observed_at: utc, ready: true, ownership_server_time: utc },
    presence: { status: 204, observed_at: utc },
  });
  assert.equal(read().last_ordinal, 0);
  const fixture = contract.cases['602-Е'], snapshot = fixture.offline_body.windows[0];
  const digest = await snapshotHash(snapshot);
  const accepted = checkWindowAck({ protocol_version: 1, items: [fixture.correct_ack] }, snapshot, digest);
  const pending = checkWindowAck({ protocol_version: 1, items: [fixture.pending_ack] }, snapshot, digest);
  await receipt.show(pending, subject);
  assert.equal(read().last_ordinal, 0);
  const first = receipt.show(accepted, subject);
  const second = receipt.show(accepted, subject);
  while (delayed.length < 2) await new Promise(resolve => setImmediate(resolve));
  delayed[1].resolve('newer');
  await second;
  delayed[0].resolve('older');
  await first;
  assert.deepEqual(read().records.map(row => [row.ordinal, row.commitment, row.commitment_status]),
    [[1, 'older', 'ready'], [2, 'newer', 'ready']]);
  const failed = receipt.show(accepted, subject);
  while (delayed.length < 3) await new Promise(resolve => setImmediate(resolve));
  assert.equal(read().records[2].commitment_status, 'pending');
  delayed[2].reject(new Error('digest unavailable'));
  await failed;
  assert.equal(read().records[2].commitment_status, 'error');
  assert.equal(read().records[2].commitment, null);
  const outstanding = receipt.show(accepted, subject);
  while (delayed.length < 4) await new Promise(resolve => setImmediate(resolve));
  receipt.close();
  delayed[3].resolve('after-stop');
  await outstanding;
  assert.equal(panel.removed, true);
  receipt.observeRequest({ kind: 'presence', status: 503, observed_at: utc });
  assert.equal(content.textContent, '');

  const secondReceipt = createWindowReceipt(win);
  assert.equal(JSON.parse(body.children.at(-1).children[1].textContent).requests, undefined);
  for (let index = 0; index < 33; index++) void secondReceipt.show(accepted, subject);
  assert.equal(JSON.parse(body.children.at(-1).children[1].textContent).evicted, 1);
  const log = JSON.parse(body.children.at(-1).children[1].textContent);
  assert.equal(log.last_ordinal, 33);
  assert.equal(log.records.length, 32);
  assert.equal(log.records[0].ordinal, 2);
  secondReceipt.close();
});


test('609-D ACK binds exact own contribution while permitting a protected aggregate', async () => {
  const base = contract.cases['602-Е'].offline_body.windows[0];
  const snapshot = { ...base, active_from: '2026-11-27T06:10:00.000Z', active_through: '2026-11-27T06:15:00.000Z' };
  const digest = await snapshotHash(snapshot);
  const own = { ...snapshot, payload_hash: digest, revision: 7, rebase_at: '2026-11-27T06:10:00.000Z' };
  const aggregate = { ...own, stats: [{ ...snapshot.stats[0], active_ms: snapshot.stats[0].active_ms + 1 }] };
  const ack = { ...snapshot, index: 0, payload_hash: digest, status: 'committed', code: 'committed',
    confirmed: aggregate, confirmed_contribution: own };
  const check = row => checkWindowAck({ protocol_version: 1, items: [row] }, snapshot, digest);
  assert.equal(check(ack).kind, 'accepted');
  assert.equal(check({ ...ack, confirmed: null }).kind, 'accepted');
  assert.equal(check({ ...ack, status: 'duplicate', code: 'same_payload' }).kind, 'accepted');
  assert.equal(check({ ...ack, confirmed_contribution: null }).kind, 'retry');
  assert.equal(check({ ...ack, confirmed_contribution: { ...own, stats: aggregate.stats } }).kind, 'retry');
  assert.equal(check({ ...ack, confirmed_contribution: { ...own, seq: own.seq + 1 } }).kind, 'retry');
  assert.equal(check({ ...ack, confirmed: { ...aggregate, payload_hash: 'a'.repeat(64) } }).kind, 'retry');
  assert.equal(check({ ...ack, confirmed: { ...aggregate, stats: [{ ...aggregate.stats[0], active_ms: -1 }] } }).kind, 'retry');
  assert.equal(check({ ...ack, confirmed: { ...aggregate, stats: [aggregate.stats[0], aggregate.stats[0]] } }).kind, 'retry');
  assert.equal(check({ ...ack, status: 'stale', code: 'stale_epoch' }).kind, 'quarantine');
  const outside = check({ ...ack, status: 'rejected', code: 'outside_ownership', payload_hash: null });
  assert.equal(outside.kind, 'quarantine');
  assert.equal(outside.reason, 'writer_conflict');
  const future = check({ ...ack, status: 'rejected', code: 'future_clock', payload_hash: null });
  assert.equal(future.kind, 'retry');
  assert.equal(future.reason, 'clock_untrusted');
});


test('presence capability failure does not disable existing windows delivery', async () => {
  const source = { now: () => ({ wall: Date.parse(contract.clock), mono: 0 }), uuid: () => writer.writer_id, random: () => 1 };
  const lifecycle = new AbortController();
  const paths = [];
  const transport = new WindowTransport(source, subject, async (path, init) => {
    paths.push(path);
    if (path.endsWith('/grant')) return new Response(JSON.stringify({ ...writer, protocol_version: 1, grant: 'synthetic',
      subject_ref: subject, server_time: contract.clock, expires_at: new Date(source.now().wall + 300_000).toISOString() }));
    assert.equal(init.headers.Authorization, 'Bearer synthetic');
    if (path.endsWith('/presence')) return new Response(null, { status: 404 });
    return new Response(JSON.stringify({ protocol_version: 1, items: [] }));
  }, '/presence-independent');
  await transport.authorize(writer, lifecycle.signal);
  await assert.rejects(transport.sendPresence('{}', lifecycle.signal, false), error => error.status === 404);
  assert.equal(transport.unsupportedCapability, false);
  assert.deepEqual(await transport.send('{}', lifecycle.signal, false), { protocol_version: 1, items: [] });
  assert.equal(paths.length, 3);
});


test('609-D ownership grant rejects missing capability, malformed bounds and stale generation', async () => {
  const source = { now: () => ({ wall: Date.parse(contract.clock), mono: 0 }), uuid: () => writer.writer_id, random: () => 1 };
  const signal = new AbortController().signal;
  const ownership = { valid_from: new Date(source.now().wall - 60_000).toISOString(),
    valid_until: new Date(source.now().wall + 86_400_000).toISOString(), server_epoch: 4, current: true };
  const data = { ...writer, writer_generation: 4, protocol_version: 1, grant: 'synthetic', subject_ref: subject,
    server_time: contract.clock, ownership_server_time: new Date(source.now().wall).toISOString(),
    expires_at: new Date(source.now().wall + 300_000).toISOString(), ownership };
  const seen = [];
  const transport = new WindowTransport(source, subject, async (_path, init) => {
    seen.push(JSON.parse(init.body));
    return new Response(JSON.stringify(data));
  }, '/r2-grant-test');
  const claimed = await transport.authorizeOwnership(writer, 'claim', signal);
  assert.equal(claimed.writer.writer_generation, 4);
  assert.deepEqual(claimed.ownership, ownership);
  assert.equal(seen[0].ownership, 'claim');
  const renewed = await transport.authorizeOwnership(claimed.writer, 'renew', signal);
  assert.equal(renewed.ownership.current, true);
  assert.equal(seen[1].ownership, 'renew');

  for (const bad of [
    { ...data, ownership: undefined },
    { ...data, ownership: { ...ownership, valid_from: '2026-02-31T00:00:00.000Z' } },
    { ...data, ownership: { ...ownership, valid_until: ownership.valid_from } },
    { ...data, ownership: { ...ownership, server_epoch: 0 } },
    { ...data, ownership: { ...ownership, current: false } },
  ]) {
    const t = new WindowTransport(source, subject, async () => new Response(JSON.stringify(bad)), '/r2-invalid');
    await assert.rejects(t.authorizeOwnership(writer, 'claim', signal));
    assert.equal(t.hasGrant(), false);
  }
  const stale = new WindowTransport(source, subject, async () => new Response(JSON.stringify(data)), '/r2-stale');
  await assert.rejects(stale.authorizeOwnership(writer, 'renew', signal));
  assert.equal(stale.hasGrant(), false);
  const old = { ...data, ownership: { ...ownership, current: false } };
  const historical = new WindowTransport(source, subject, async () => new Response(JSON.stringify(old)), '/r2-old');
  assert.equal((await historical.authorizeOwnership(claimed.writer, 'renew', signal)).ownership.current, false);
});


test('609-D local contribution respects ownership boundaries and retries an immutable pending body', async () => {
  const start = Date.parse('2026-11-27T06:00:00.000Z');
  const from = start + 5_000, until = start + 70_000;
  const owner = { valid_from: new Date(from).toISOString(), valid_until: new Date(until).toISOString(), server_epoch: 4, current: true };
  const ownerWriter = { ...writer, writer_generation: 4 };
  const state = ownedPartition(subject, ownerWriter, owner);
  updateLease(state, 'tab', start + 10_000, start, [{ start, end: start + 10_000, context: theory }], false);
  updateLease(state, 'tab', start + 20_000, start, [{ start: start + 10_000, end: start + 20_000, context: theory }], false);
  updateLease(state, 'tab', start + 30_000, start, [{ start: start + 20_000, end: start + 30_000, context: theory }], false);
  updateLease(state, 'tab', start + 40_000, start, [{ start: start + 30_000, end: start + 40_000, context: theory }], false);
  updateLease(state, 'tab', start + 50_000, start, [{ start: start + 40_000, end: start + 50_000, context: theory }], false);
  updateLease(state, 'tab', start + 60_000, start, [{ start: start + 50_000, end: start + 60_000, context: theory }], false);
  updateLease(state, 'tab', start + 70_000, start, [{ start: start + 60_000, end: start + 75_000, context: theory }], true);
  const claim = claimSend(state, start + 70_000, false, 'tab');
  assert.ok(claim);
  assert.equal(claim.pending.snapshot.server_epoch, 4);
  assert.equal(claim.pending.snapshot.writer_generation, 4);
  assert.equal(claim.pending.snapshot.active_from, owner.valid_from);
  assert.equal(claim.pending.snapshot.active_through, owner.valid_until);
  assert.equal(claim.pending.snapshot.stats[0].active_ms, 65_000);
  assert.ok(state.reasons.includes('writer_conflict'));
  const lost = { ...owner, current: false };
  assert.equal(reconcileOwnership(state, ownerWriter, lost), true);
  assert.equal(reconcileOwnership(state, ownerWriter, owner), false);
  assert.equal(reconcileOwnership(state, ownerWriter, { ...lost, server_epoch: 5 }), false);
  settleSend(state, claim, { kind: 'retry', reason: 'v3_unconfirmed' }, start + 71_000);
  const replay = claimSend(state, start + 71_000, false, 'tab');
  assert.equal(replay.pending.body, claim.pending.body);
  assert.equal(replay.pending.snapshot.seq, claim.pending.snapshot.seq);
  const before = structuredClone(state.windows[claim.key].stats);
  updateLease(state, 'tab', start + 72_000, start, [{ start: start + 70_000, end: start + 71_000, context: theory }], true);
  assert.deepEqual(state.windows[claim.key].stats, before);
});


test('609-D R2 late queue retains seven days without extending legacy R1 retention', () => {
  const start = Date.parse('2026-11-27T06:00:00.000Z');
  const owner = { valid_from: new Date(start).toISOString(), valid_until: new Date(start + 7 * 86_400_000).toISOString(),
    server_epoch: 4, current: true };
  const state = ownedPartition(subject, { ...writer, writer_generation: 4 }, owner);
  updateLease(state, 'tab', start + 60_000, start,
    [{ start, end: start + 60_000, context: theory }], true);
  const late = claimSend(state, start + 2 * 86_400_000, false);
  assert.ok(late);
  assert.equal(late.pending.snapshot.stats[0].active_ms, 60_000);
  assert.equal(late.pending.snapshot.active_through, new Date(start + 60_000).toISOString());

  const old = emptyPartition(subject, writer);
  updateLease(old, 'tab', start + 60_000, start,
    [{ start, end: start + 60_000, context: theory }], true);
  assert.equal(claimSend(old, start + 2 * 86_400_000, false), null);
  assert.ok(old.reasons.includes('expired'));

  claimSend(state, start + 8 * 86_400_000, false);
  assert.deepEqual(state.windows, {});
  assert.ok(state.reasons.includes('expired'));
});


test('presence acknowledges only explicit durable 204', async () => {
  const source = { now: () => ({ wall: Date.parse(contract.clock), mono: 0 }), uuid: () => writer.writer_id, random: () => 1 };
  const signal = new AbortController().signal;
  let nextStatus = 200;
  const received = [];
  const observe = event => received.push(event);
  const transport = new WindowTransport(source, subject, async path => {
    if (path.endsWith('/grant')) return new Response(JSON.stringify({ ...writer, protocol_version: 1, grant: 'synthetic',
      subject_ref: subject, server_time: contract.clock, expires_at: new Date(source.now().wall + 300_000).toISOString() }));
    return new Response(nextStatus === 204 ? null : '{}', { status: nextStatus });
  }, '/presence-204');
  await transport.authorize(writer, signal);
  assert.equal(received.length, 0);
  await assert.rejects(transport.sendPresence('{}', signal, false, observe), error => error.status === 200);
  nextStatus = 204;
  assert.equal(await transport.sendPresence('{}', signal, false, observe), null);
  assert.deepEqual(received.map(({ kind, status }) => [kind, status]), [['presence', 200], ['presence', 204]]);
  for (const row of received) {
    assert.deepEqual(Object.keys(row).sort(), ['kind', 'observed_at', 'status']);
    assert.equal(new Date(row.observed_at).toISOString(), row.observed_at);
  }
  assert.equal(await transport.sendPresence('{}', signal, false, () => { throw new Error('diagnostic'); }), null);
});

test('ownership diagnostics report only the actual HTTP outcome of the probe', async () => {
  const source = { now: () => ({ wall: Date.parse(contract.clock), mono: 0 }), uuid: () => writer.writer_id, random: () => 1 };
  const signal = new AbortController().signal;
  const pgTime = new Date(source.now().wall + 500).toISOString();
  const grant = { ...writer, protocol_version: 1, grant: 'private-bearer', subject_ref: subject,
    server_time: contract.clock, expires_at: new Date(source.now().wall + 300_000).toISOString() };
  let next = { ...grant, ownership_ready: true, ownership_server_time: pgTime };
  let status = 200;
  const sentModes = [], received = [];
  const transport = new WindowTransport(source, subject, async (_path, init) => {
    sentModes.push(JSON.parse(init.body).ownership);
    if (!status) throw new TypeError('connection failed');
    return new Response(JSON.stringify(next), { status });
  }, '/observe-probe');
  const observe = event => received.push(event);
  await transport.authorize(writer, signal);
  assert.deepEqual(received, []);
  assert.equal(await transport.probeOwnership(writer, signal, observe), true);
  next = { ...grant, ownership_ready: false };
  assert.equal(await transport.probeOwnership(writer, signal, observe), false);
  next = { ...grant, ownership_ready: true, ownership_server_time: 'bad-clock' };
  await assert.rejects(transport.probeOwnership(writer, signal, observe), /ownership clock/);
  status = 503;
  await assert.rejects(transport.probeOwnership(writer, signal, observe), error => error.status === 503);
  status = 0;
  await assert.rejects(transport.probeOwnership(writer, signal, observe), /connection failed/);
  assert.deepEqual(sentModes, [undefined, 'probe', 'probe', 'probe', 'probe', 'probe']);
  for (const row of received) assert.equal(new Date(row.observed_at).toISOString(), row.observed_at);
  assert.deepEqual(received.map(({ observed_at, ...row }) => row), [
    { kind: 'ownership_probe', status: 200, ready: true, ownership_server_time: pgTime },
    { kind: 'ownership_probe', status: 200, ready: false },
    { kind: 'ownership_probe', status: 200 },
    { kind: 'ownership_probe', status: 503 },
  ]);
});
