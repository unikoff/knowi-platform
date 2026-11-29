import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {createRequire} from 'node:module';

const repo = process.argv[3];
const require = createRequire(path.join(repo, 'apps/web/package.json'));
const ts = require('typescript');
function load(relative, replacements = {}, transform = value => value) {
  const source = transform(fs.readFileSync(path.join(repo, 'apps/web/src', relative), 'utf8'));
  const code = ts.transpileModule(source, {compilerOptions: {module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020}}).outputText;
  const module = {exports: {}};
  new Function('require', 'module', 'exports', code)(id => replacements[id] ?? require(id), module, module.exports);
  return module.exports;
}
const nativeFetch = globalThis.fetch;
const requests = [];
globalThis.fetch = (url, init) => {
  requests.push({url, init});
  return nativeFetch(process.argv[2] + url, init);
};
const client = load('shared/api/client.ts', {'../course-paths': {resolveCourseRoute: () => null}}, source => source.replaceAll('import.meta.env.BASE_URL', '"/"'));
const api = load('features/account/api.ts', {'../../shared/api/client': client});
const dates = load('shared/lib/dates.ts');
const effects = [];
const hook = load('features/account/useRecordActivityVisit.ts', {
  react: {useEffect: effect => effects.push(effect), useRef: value => ({current: value})},
  './api': api,
  '../../shared/lib/dates': dates,
});
const events = [];
globalThis.window = {dispatchEvent: event => events.push(event)};
hook.useRecordActivityVisit(42, 'server', 'corp611');
const stop = effects[0]();
for (let i = 0; i < 100 && !events.length; i++) await new Promise(resolve => setTimeout(resolve, 10));
stop();
assert.equal(events.length, 1, 'consumer did not dispatch');
assert.equal(events[0].type, 'pymentor:activity-updated');
assert.equal(events[0].detail.activity_date, '2026-11-18', 'CONTRACT: missing or wrong activity_date');
const payload = await api.recordActivityVisit();
assert.equal(payload.activity_date, '2026-11-18');
assert.ok(Object.hasOwn(payload, 'visited_at'));
assert.equal(requests[0].url, '/api/user/activity/visit');
assert.equal(requests[0].init.method, 'POST');
assert.equal(requests[0].init.body, '{}');
console.log('CORP611_WEB_CONSUMER_OK');
