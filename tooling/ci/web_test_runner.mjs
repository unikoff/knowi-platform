// CORP-619 experimental runner. It must not replace the mandatory release path
// until its independent manifest and live Actions comparison have been accepted.
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { spawnSync } from "node:child_process";
import { discoverCourses } from "../../apps/web/tools/course-registry.mjs";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const app = path.join(root, "apps/web");
const reporter = path.join(root, "tooling/ci/web_test_reporter.mjs");
const reporterUrl = pathToFileURL(reporter).href;
const marker = "@@KNOWI_TEST_EVENT@@";
const standalone = ["tooling/courses/test_course_ui.cjs", "tooling/courses/test_lesson_structure.cjs", "tooling/courses/test_lesson_visuals.cjs", "apps/web/tests/check_candidate_types.mjs", "apps/web/tests/test_task_result_render.mjs"];
const operation = "apps/web/src/features/admin/OperationRow.test.mjs";
const fallback = "apps/web/src/features/admin/OperationRow.fallback.test.mjs";
const operationIds = [
  `${fallback} :: missing reason uses reviewed fallback text`,
  `${operation} :: audit renders the actual R4/R5 action labels, scope title and human-entered reason`,
  `${operation} :: unknown and anonymized audit records do not expose internal identifiers or redacted reason`,
];
const relative = file => path.relative(root, file).split(path.sep).join("/");
function collect(directory, into) {
  for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
    const full = path.join(directory, entry.name);
    if (entry.isDirectory() && !["node_modules", ".cache", ".local", "dist"].includes(entry.name)) collect(full, into);
    else if (entry.isFile() && /\.test\.(mjs|cjs)$/.test(entry.name)) into.add(relative(full));
  }
}
function discovery() {
  const files = new Set();
  for (const directory of [path.join(app, "src"), path.join(app, "tools"), path.join(root, "courses/shared/ui"), path.join(root, "courses/shared/demo"), ...discoverCourses().map(course => course.frontendDir)]) collect(directory, files);
  if (!files.size) throw new Error("No browser regression tests discovered");
  return [...files].sort();
}
function validFile(file) {
  if (typeof file !== "string" || file.includes("\\") || path.posix.isAbsolute(file) || file.split("/").includes("..") || !/\.test\.(mjs|cjs)$/.test(file)) throw new Error(`Invalid test path: ${file}`);
  if (!fs.statSync(path.join(root, file)).isFile()) throw new Error(`Test is not a file: ${file}`);
  return file;
}
function events(stdout) {
  const records = [], diagnostics = [], other = [], stacks = new Map();
  for (const line of stdout.split(/\r?\n/)) {
    if (!line.startsWith(marker)) { if (line) other.push(line); continue; }
    const event = JSON.parse(line.slice(marker.length)), d = event.data;
    if (event.type === "test:diagnostic") { diagnostics.push(d.message); continue; }
    if (event.type === "test:stderr" || event.type === "test:stdout") { other.push(`${event.type}: ${d.message}`); continue; }
    if (!d.file) throw new Error("Node event missing test file");
    const file = relative(d.file), stack = stacks.get(file) ?? [];
    if (event.type === "test:start") { stack.length = d.nesting; stack[d.nesting] = d.name; stacks.set(file, stack); continue; }
    const fileFailure = event.type === "test:fail" && d.nesting === 0 && path.resolve(app, d.name) === path.resolve(d.file);
    const names = fileFailure ? ["[file execution]"] : [...stack.slice(0, d.nesting), d.name];
    if (names.some(name => !name)) throw new Error(`Missing parent test name: ${file} ${d.name}`);
    records.push({id: `${file} :: ${names.join(" > ")}`, file, name: names.join(" > "), status: fileFailure ? "error" : d.skip ? "skip" : d.todo ? "todo" : event.type === "test:pass" ? "pass" : "fail", reason: d.skip ? String(d.skip === true ? "skipped" : d.skip) : d.todo ? String(d.todo === true ? "todo" : d.todo) : undefined, error: d.details?.error ?? undefined, kind: d.details?.type ?? "test", duration_ms: d.details?.duration_ms ?? null});
  }
  return {records, diagnostics, other};
}
function run(args) {
  const started = Date.now();
  const result = spawnSync(process.execPath, args, {cwd: app, encoding: "utf8", maxBuffer: 64 * 1024 * 1024});
  const parsed = events(result.stdout ?? "");
  return {completed: !result.error && result.status !== null, exit_code: result.status, signal: result.signal, error: result.error?.message ?? null, duration_ms: Date.now() - started, stderr: result.stderr ?? "", ...parsed};
}
function argumentsOf() {
  const args = process.argv.slice(2), out = {};
  while (args.length) { const key = args.shift(); if (!["--selector", "--output", "--expected", "--context", "--planned-output", "--planned-ids"].includes(key) || !args.length || out[key]) throw new Error(`Invalid option ${key}`); out[key] = args.shift(); }
  if (!out["--selector"] || !out["--output"]) throw new Error("Usage: node web_test_runner.mjs --selector selector.json --output report.json [--expected ids.json]");
  return out;
}
const options = argumentsOf();
const selector = JSON.parse(fs.readFileSync(options["--selector"], "utf8"));
let files, scripts = [], plannedIds = null, registry = null;
if (selector.type === "discovery" && selector.values?.length === 1 && selector.values[0] === "legacy.web.release") {
  registry = run([path.join(app, "tools/course-registry.mjs")]);
  if (!registry.completed || registry.exit_code !== 0) throw new Error("Course registry failed before discovery");
  files = discovery(); scripts = standalone;
} else if (selector.type === "discovery" && selector.values?.length === 1 && selector.values[0] === "web-operation-row-v1") {
  files = [operation, fallback]; plannedIds = operationIds;
} else if (selector.type === "ids" && Array.isArray(selector.values) && selector.values.length) {
  plannedIds = selector.values;
  const selectedFiles = new Set(), selectedScripts = new Set();
  for (const id of plannedIds) {
    const parts = id.split(" :: ");
    if (parts.length !== 2 || !parts[1]) throw new Error(`Invalid test ID: ${id}`);
    if (standalone.includes(parts[0])) selectedScripts.add(parts[0]);
    else selectedFiles.add(validFile(parts[0]));
  }
  files = [...selectedFiles].sort(); scripts = standalone.filter(file => selectedScripts.has(file));
} else throw new Error("Unsupported Web selector; use conservative legacy.web.release");
files.forEach(validFile);
function readIds(option) {
  if (!option) return null;
  const manifest = JSON.parse(fs.readFileSync(option, "utf8"));
  if (!Array.isArray(manifest) || manifest.some(x => typeof x !== "string")) throw new Error("ID manifest must be an array of strings");
  return manifest;
}
const expected = readIds(options["--expected"]);
if (options["--planned-ids"]) {
  if (plannedIds) throw new Error("Selector already defines planned IDs");
  plannedIds = readIds(options["--planned-ids"]);
}
const context = options["--context"] ? JSON.parse(fs.readFileSync(options["--context"], "utf8")) : null;
if (context && (context.service !== "web" || !plannedIds || !options["--planned-output"])) throw new Error("Evidence context requires service=web, selector-derived planned IDs and a prior planned-output");
if (options["--planned-output"]) fs.writeFileSync(options["--planned-output"], JSON.stringify({...context, schema_version: "1", ids: plannedIds, files, scripts}, null, 2) + "\n");
const executionStarted = Date.now();
const tests = files.length ? run(["--test", "--test-concurrency=1", `--test-reporter=${reporterUrl}`, ...files.map(file => path.join(root, file))]) : {completed: true, exit_code: 0, signal: null, error: null, duration_ms: 0, stderr: "", records: [], diagnostics: [], other: []};
const scriptResults = scripts.map(file => ({path: file, ...run([`--test-reporter=${reporterUrl}`, path.join(root, file)])}));
const scriptCompletion = scriptResults.map(s => ({id: `${s.path} :: [script]`, file: s.path, name: "[script]", status: s.completed && s.exit_code === 0 ? "pass" : "fail", kind: "script", duration_ms: s.duration_ms}));
const allRecords = [...tests.records, ...scriptResults.flatMap(s => s.records), ...scriptCompletion];
const actual = allRecords.map(r => r.id), seen = new Set(), duplicates = [...new Set(actual.filter(id => seen.has(id) || !seen.add(id)))];
const planned = plannedIds ? [...plannedIds].sort() : null;
const plannedSet = new Set(planned ?? []), actualSet = new Set(actual);
const missing = planned ? [...plannedSet].filter(id => !actualSet.has(id)).sort() : null;
const unexpected = planned ? [...actualSet].filter(id => !plannedSet.has(id)).sort() : null;
const results = allRecords.map(r => ({id: r.id, outcome: r.status === "pass" ? "passed" : r.status === "fail" ? "failed" : r.status === "error" ? "error" : "skipped", attempt: 1, ...(r.reason ? {reason: r.reason} : {}), file: r.file, name: r.name, kind: r.kind, duration_ms: r.duration_ms, ...(r.error ? {error: r.error} : {})}));
const expectedSet = new Set(expected ?? []);
const missingExpected = expected ? [...expectedSet].filter(id => !actualSet.has(id)).sort() : null;
const unexpectedExpected = expected ? [...actualSet].filter(id => !expectedSet.has(id)).sort() : null;
const report = {...context, schema_version: "1", environment_ready: context?.environment_ready === true && process.version === "v24.18.0", duration_seconds: (Date.now() - executionStarted) / 1000, results, version: 1, node: process.version, selector, planned_files: files, planned_scripts: scripts, planned_ids: planned, expected_ids: expected, actual_ids: actual, missing, unexpected, missing_expected: missingExpected, unexpected_expected: unexpectedExpected, duplicates, registry, tests, scripts: scriptResults, exact_id_comparison_available: !!planned};
fs.writeFileSync(options["--output"], JSON.stringify(report, null, 2) + "\n");
const failed = !tests.completed || tests.exit_code !== 0 || (files.length > 0 && !tests.records.length) || scriptResults.some(s => !s.completed || s.exit_code !== 0) || allRecords.some(r => r.status !== "pass") || duplicates.length || (planned && (missing.length || unexpected.length || new Set(planned).size !== planned.length)) || (expected && (missingExpected.length || unexpectedExpected.length || expectedSet.size !== expected.length));
if (failed) process.exitCode = 1;
