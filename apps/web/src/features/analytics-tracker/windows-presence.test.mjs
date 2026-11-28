import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import ts from 'typescript';

function load(file, imports = {}) {
  const source = readFileSync(new URL(file, import.meta.url), 'utf8');
  const js = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  }).outputText;
  const module = { exports: {} };
  new Function('require', 'module', 'exports', js)(name => imports[name], module, module.exports);
  return module.exports;
}

const windows = load('./windows.ts');
const { claimPresence, observeContext, observeCourse, settlePresence } =
  load('./windows-presence.ts', { './windows': windows });
const now = Date.parse('2026-11-28T09:04:00+03:00');
const practice = {
  position: { course_id: 'course-b', lesson_id: 'lesson-1', tool_id: 'practice' }, catalogVersion: 'course-b-v1',
};

test('a course opening and a competing lesson are observed with no measured trajectory', () => {
  const state = {};
  observeCourse(state, 'course-a', 'course-a-v1', now);
  observeContext(state, practice, now + 1000);
  const opening = claimPresence(state, now + 1000);
  assert.deepEqual(JSON.parse(opening.body), {
    protocol_version: 1, activity_date: '2026-11-28', slot_no: 37,
    course_id: 'course-a', lesson_id: null, tool_id: null, catalog_version: 'course-a-v1',
  });
  assert.equal(claimPresence(state, now + 1001), undefined);
  settlePresence(state, opening, { kind: 'confirmed' }, now + 1001, 0.5);
  const competing = claimPresence(state, now + 1001);
  assert.deepEqual(JSON.parse(competing.body), {
    protocol_version: 1, activity_date: '2026-11-28', slot_no: 37,
    ...practice.position, catalog_version: 'course-b-v1',
  });
  settlePresence(state, competing, { kind: 'confirmed' }, now + 1002, 0.5);
  observeContext(state, { ...practice, position: { ...practice.position, tool_id: 'theory' } }, now + 15000);
  observeCourse(state, 'course-a', 'course-a-v1', now + 15000);
  assert.equal(claimPresence(state, now + 15000), undefined);
});

test('one course opening survives in each observed quarter and across Moscow midnight', () => {
  const state = {};
  for (const instant of [now, now + 2 * windows.WINDOW_MS, now + 4 * windows.WINDOW_MS, now + 24 * windows.HOUR_MS]) {
    observeCourse(state, 'course-a', 'course-a-v1', instant);
    observeCourse(state, 'course-a', 'course-a-v1', instant + 1);
  }
  const settledAt = now + 24 * windows.HOUR_MS;
  const coordinates = [];
  for (let index = 0; index < 4; index += 1) {
    const claim = claimPresence(state, settledAt);
    const { activity_date, slot_no } = JSON.parse(claim.body);
    coordinates.push([activity_date, slot_no]);
    settlePresence(state, claim, { kind: 'confirmed' }, settledAt, 0.5);
  }
  assert.deepEqual(coordinates, [['2026-11-28', 37], ['2026-11-28', 39], ['2026-11-28', 41], ['2026-11-29', 37]]);
  assert.equal(claimPresence(state, settledAt), undefined);
});

test('reload after a missing reply and grant refresh preserve bytes and fence stale replies', () => {
  const before = {};
  observeContext(before, practice, now);
  const first = claimPresence(before, now);
  const after = JSON.parse(JSON.stringify(before));
  const later = now + windows.REQUEST_TIMEOUT;
  const retry = claimPresence(after, later);
  assert.equal(retry.body, first.body);
  assert.equal(retry.attempt, first.attempt + 1);
  settlePresence(after, first, { kind: 'confirmed' }, later, 0.5);
  assert.equal(settlePresence(after, retry, { kind: 'unauthorized' }, later, 0.5), 'refresh');
  const refreshed = claimPresence(after, later);
  assert.equal(refreshed.body, first.body);
  assert.equal(settlePresence(after, refreshed, { kind: 'unauthorized' }, later, 0.5), undefined);
  assert.deepEqual(after.presence.losses, ['rejected']);
  assert.equal(claimPresence(after, later + 20000), undefined);
  assert.equal(claimPresence({}, later + 20000), undefined);
});

test('retry backoff and expiry do not restamp a presence into a different day', () => {
  const state = {};
  observeContext(state, practice, now);
  const first = claimPresence(state, now);
  settlePresence(state, first, { kind: 'retry', retryAfter: 30_000 }, now, 0.5);
  assert.equal(claimPresence(state, now + 29_999), undefined);
  const retry = claimPresence(state, now + 30_000);
  assert.equal(retry.body, first.body);
  assert.equal(claimPresence(state, now + 25 * windows.HOUR_MS), undefined);
  assert.deepEqual(state.presence.losses, ['expired']);
});
