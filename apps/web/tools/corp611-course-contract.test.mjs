import assert from 'node:assert/strict';
import test from 'node:test';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {createRequire} from 'node:module';
import {fileURLToPath, pathToFileURL} from 'node:url';
import {discoverCourseRegistry} from './course-registry.mjs';
import {readCourseDocument} from './course-document.mjs';

const toolDir = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(toolDir, '../../..');
const coursesRoot = path.join(root, 'courses');
const require = createRequire(import.meta.url);

test('each enabled registered course is present in isolated generated Web registry', async () => {
  const raw = readCourseDocument(path.join(coursesRoot, 'registry.json'));
  const expected = raw.courses.filter(entry => entry.enabled).map(entry => entry.course_id).sort();
  const actual = discoverCourseRegistry(coursesRoot).courses;
  assert.ok(expected.length, 'registry must not be empty');
  assert.deepEqual(actual.map(course => course.id).sort(), expected);
  const fixture = fs.mkdtempSync(path.join(os.tmpdir(), 'corp611-generated-'));
  try {
    const isolatedCourses = path.join(fixture, 'courses');
    const isolatedTools = path.join(fixture, 'apps/web/tools');
    const isolatedModules = path.join(fixture, 'apps/web/node_modules');
    fs.mkdirSync(isolatedCourses, {recursive: true});
    fs.mkdirSync(isolatedTools, {recursive: true});
    fs.mkdirSync(isolatedModules, {recursive: true});
    fs.copyFileSync(path.join(coursesRoot, 'registry.json'), path.join(isolatedCourses, 'registry.json'));
    for (const name of ['course-registry.mjs', 'course-document.mjs']) fs.copyFileSync(path.join(toolDir, name), path.join(isolatedTools, name));
    fs.cpSync(path.dirname(require.resolve('yaml/package.json')), path.join(isolatedModules, 'yaml'), {recursive: true});
    for (const record of raw.courses) {
      const srcManifest = path.join(coursesRoot, record.manifest);
      const targetManifest = path.join(isolatedCourses, record.manifest);
      const manifest = readCourseDocument(srcManifest);
      fs.mkdirSync(path.dirname(targetManifest), {recursive: true});
      fs.copyFileSync(srcManifest, targetManifest);
      for (const relative of Object.values(manifest.frontend)) {
        if (typeof relative !== 'string' || !relative.startsWith('frontend/')) continue;
        const source = path.join(path.dirname(srcManifest), relative);
        const dest = path.join(path.dirname(targetManifest), relative);
        fs.mkdirSync(path.dirname(dest), {recursive: true});
        fs.copyFileSync(source, dest);
      }
    }
    const isolated = await import(pathToFileURL(path.join(isolatedTools, 'course-registry.mjs')).href);
    assert.deepEqual(isolated.generateCourses().map(course => course.id).sort(), expected);
    const loaders = fs.readFileSync(path.join(fixture, 'apps/web/.cache/course-registry/generated-loaders.ts'), 'utf8');
    const ids = fs.readFileSync(path.join(fixture, 'apps/web/.cache/course-registry/course-ids.ts'), 'utf8');
    for (const course of actual) {
      assert.ok(loaders.includes(`${JSON.stringify(course.id)}:`), `${course.id} loader missing`);
      assert.ok(ids.includes(`"id":${JSON.stringify(course.id)}`), `${course.id} catalog id missing`);
      for (const entry of Object.values(course.entries)) assert.ok(fs.statSync(entry).isFile(), entry);
    }
    const first = raw.courses.find(entry => entry.enabled);
    const manifest = readCourseDocument(path.join(isolatedCourses, first.manifest));
    fs.unlinkSync(path.join(path.dirname(path.join(isolatedCourses, first.manifest)), manifest.frontend.course));
    assert.throws(() => isolated.discoverCourseRegistry(isolatedCourses), /ENOENT|frontend|course/);
  } finally {
    fs.rmSync(fixture, {recursive: true, force: true});
  }
});
