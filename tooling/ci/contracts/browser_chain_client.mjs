// Consumes actual collector ACKs captured through the Core gateway by pytest.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';

const [webRoot, trackerPath] = process.argv.slice(2);
const require = createRequire(pathToFileURL(`${webRoot}/package.json`));
const ts = require('typescript');
const js = ts.transpileModule(fs.readFileSync(trackerPath, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText;
const module = { exports: {} };
new Function('require', 'module', 'exports', js)(require, module, module.exports);
const { AnalyticsTracker, VolatileQueue } = module.exports;
const { payload, first, retry } = JSON.parse(fs.readFileSync(0, 'utf8'));

async function run(incompatible) {
  let mono = 0;
  const calls = [];
  const clock = { now: () => ({ mono, wall: Date.parse('2026-11-16T10:00:00Z') }),
    uuid: () => 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', random: () => 0 };
  const queue = new VolatileQueue();
  const tracker = new AnalyticsTracker({ clock, queue, grant: async () => 'signed-grant',
    send: async (_grant, body) => {
      calls.push(body);
      if (!incompatible && calls.length === 1) throw Error('response lost after provider commit');
      const response = structuredClone(incompatible ? first : retry);
      if (incompatible) response.items[1].status = 'incompatible-v99';
      return { status: 200, body: response };
    },
  }, true);
  tracker.start(); tracker.setIdentity('synthetic', 'user');
  queue.write(payload.events.map(event => ({ event, createdAt: 0, attempts: 0 })));
  await tracker.flush();
  if (incompatible) {
    assert.deepEqual(calls[0], payload);
    assert.deepEqual(queue.read().map(item => item.event.event_id), [payload.events[1].event_id]);
    assert.equal(tracker.testCounters().malformedAck, 1);
  } else {
    assert.equal(queue.read().length, 2);
    mono += 1000;
    await tracker.flush();
    assert.deepEqual(calls, [payload, payload]);
    assert.equal(queue.read().length, 0);
    assert.equal(tracker.testCounters().rejected, 1);
  }
}
await run(false);
await run(true);
