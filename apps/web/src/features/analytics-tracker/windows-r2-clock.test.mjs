import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import test from 'node:test';
import ts from 'typescript';

const require = createRequire(import.meta.url);
function load(name, imports = {}) {
  const source = readFileSync(new URL(name, import.meta.url), 'utf8');
  const js = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } }).outputText;
  const module = { exports: {} };
  new Function('require', 'module', 'exports', js)(id => imports[id] ?? require(id), module, module.exports);
  return module.exports;
}
const windows = load('./windows.ts');
const legacy = load('./transport.ts');
const { WindowTransport } = load('./windows-transport.ts', { './windows': windows, './transport': legacy });
const subject = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
const writer = { writer_id: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', writer_generation: 1 };

test('R2 uses lower-bound PG clock despite unrelated Core clock and network RTT', async () => {
  let mono = 0, localWall = Date.parse('2026-11-27T06:00:00.000Z');
  let pg = Date.parse('2026-11-27T08:00:00.000Z');
  const core = Date.parse('2026-11-27T14:00:00.000Z');
  const source = { now: () => ({ mono, wall: localWall }), uuid: () => writer.writer_id, random: () => 1 };
  const transport = new WindowTransport(source, subject, async () => {
    mono += 200; localWall += 200;
    const data = { protocol_version: 1, writer_id: writer.writer_id, writer_generation: 4, subject_ref: subject,
      grant: 'synthetic', server_time: new Date(core).toISOString(), expires_at: new Date(core + 300000).toISOString(),
      ownership_server_time: new Date(pg).toISOString(),
      ownership: { valid_from: new Date(pg + 1000).toISOString(), valid_until: new Date(pg + 86400000).toISOString(),
        server_epoch: 4, current: true } };
    return new Response(JSON.stringify(data));
  }, '/pg-independent');
  const grant = await transport.authorizeOwnership(writer, 'claim', new AbortController().signal);
  assert.equal(grant.writer.writer_generation, 4);
  assert.equal(transport.project(source.now()), pg);
  mono += 1000; localWall += 1000;
  assert.equal(transport.project(source.now()), pg + 1000);
  pg += 800;
  await transport.authorizeOwnership(grant.writer, 'renew', new AbortController().signal);
  assert.ok(transport.project(source.now()) <= pg, 'refresh cannot project later than sampled PG time');
});

test('R2 missing PG sample fails closed while R1 contract remains available', async () => {
  const stamp = Date.parse('2026-11-27T06:00:00.000Z');
  const source = { now: () => ({ mono: 0, wall: stamp }), uuid: () => writer.writer_id, random: () => 1 };
  const response = { ...writer, protocol_version: 1, grant: 'synthetic', subject_ref: subject,
    server_time: new Date(stamp).toISOString(), expires_at: new Date(stamp + 300000).toISOString(),
    ownership_ready: true };
  const transport = new WindowTransport(source, subject, async () => new Response(JSON.stringify(response)), '/no-pg-sample');
  await assert.rejects(transport.probeOwnership(writer, new AbortController().signal), /ownership clock/);
  assert.equal(transport.hasGrant(), false);
  await transport.authorize(writer, new AbortController().signal);
  assert.equal(transport.hasGrant(), true);
});
