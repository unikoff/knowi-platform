import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import ts from "typescript";
import * as measurementWindow from "../analytics-reporting/measurement-window.ts";

function load(file, imports = {}) {
  const source = fs.readFileSync(new URL(file, import.meta.url), "utf8");
  const {outputText} = ts.transpileModule(source, {compilerOptions: {module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020}});
  const module = {exports: {}};
  new Function("require", "module", "exports", outputText)(name => imports[name], module, module.exports);
  return module.exports;
}

const metadata = {"../analytics-reporting/measurement-window": measurementWindow};
const adapter = load("./course-statistics-analytics.ts", metadata);
const {mergeCalendarDelta} = load("./calendar-delta.ts", {...metadata, "./course-statistics-analytics": adapter});
const dates = ["2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19"];
const range = {courseId: "backend", from: dates[0], to: dates[3]};
const closed = dates.slice(0, 2);
const generation = "a".repeat(64);
const revisions = closed.map((date, index) => ({date, token: String(index + 1).repeat(64)}));
const saved = [{date: closed[0], revision: revisions[0].token, uniqueVisitors: 1, activeMs: 60000, theoryMs: 60000, practiceMs: 0}];
const delta = {
  history_generation: generation,
  revisions,
  reused_dates: [closed[0]],
  daily: [{date: dates[3], unique_visitors: 1, active_ms: 120000, theory_ms: 0, practice_ms: 120000}],
  as_of: "2026-11-19T10:00:00Z",
};

test("late calendar revisions keep exact values and window metadata in delta and ordinary reports", () => {
  const metadata = {
    effective_from_time: "2026-11-15T21:00:00Z", effective_to_time: "2026-11-19T10:07:00Z",
    current_slot_partial: true, confirmed_as_of: "2026-11-19T10:07:00Z",
  };
  const initial = mergeCalendarDelta({...delta, ...metadata}, range, dates, closed, saved, generation);
  assert.equal(initial.report.totals.active_ms, 180000);
  const lateDay = {date: closed[0], unique_visitors: 1, active_ms: 90000, theory_ms: 90000, practice_ms: 0};
  const lateRevision = {date: closed[0], token: "3".repeat(64)};
  const late = mergeCalendarDelta({...delta, ...metadata, reused_dates: [], revisions: [lateRevision, revisions[1]],
    daily: [lateDay, ...delta.daily]}, range, dates, closed, saved, generation);
  const full = {...initial.report, daily: [lateDay, ...delta.daily],
    totals: {unique_visitors: 1, active_ms: 210000, theory_ms: 90000, practice_ms: 120000}};
  assert.deepEqual(adapter.courseSnapshot(late.report, range, dates), adapter.courseSnapshot(full, range, dates));
  const snapshot = adapter.courseSnapshot(late.report, range, dates);
  assert.equal(snapshot.days[0].activeMs, 90000);
  assert.deepEqual(snapshot.measurementWindow, metadata);
});

test("cached metrics and fetched days produce the same single-learner totals and only closed days are written", () => {
  const result = mergeCalendarDelta(delta, range, dates, closed, saved, generation);
  assert.deepEqual(result.report.totals, {unique_visitors: 1, active_ms: 180000, theory_ms: 60000, practice_ms: 120000});
  assert.deepEqual(result.report.daily.map(day => day.date), [dates[0], dates[3]]);
  assert.deepEqual(result.replacedDates, [dates[1]]);
  assert.deepEqual(result.rows, [{date: dates[1], revision: revisions[1].token, activeMs: 0, theoryMs: 0, practiceMs: 0, uniqueVisitors: 0}]);
});

test("a day cannot be reused after a restore, with a different revision, or without saved values", () => {
  assert.equal(mergeCalendarDelta(delta, range, dates, closed, saved, "b".repeat(64)), null);
  assert.equal(mergeCalendarDelta(delta, range, dates, closed, [{...saved[0], revision: "c".repeat(64)}], generation), null);
  assert.equal(mergeCalendarDelta(delta, range, dates, closed, [], generation), null);
  assert.equal(mergeCalendarDelta({...delta, reused_dates: [dates[2]]}, range, dates, closed, saved, generation), null);
});

test("coverage comes from every delta response, including reused days, and is not cached", () => {
  const partial = mergeCalendarDelta({...delta, quality: "partial"}, range, dates, closed, saved, generation);
  const unknown = mergeCalendarDelta({...delta, quality: "unknown"}, range, dates, closed, saved, generation);
  const legacy = mergeCalendarDelta(delta, range, dates, closed, saved, generation);
  assert.equal(partial.report.quality, "partial");
  assert.equal(unknown.report.quality, "unknown");
  assert.equal(legacy.report.quality, "unknown");
  assert.deepEqual(partial.report.totals, unknown.report.totals);
  assert.deepEqual(partial.rows, unknown.rows);
  assert.equal(adapter.courseSnapshot(partial.report, range, dates).quality, "partial");
});