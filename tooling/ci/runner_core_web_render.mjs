// Consume the actual Core-projected result using the real Web TaskResult component.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";

const root = process.cwd();
const frontend = process.env.PYMENTOR_FRONTEND_ROOT ?? path.join(root, "apps/web");
const requireFromFrontend = createRequire(path.join(frontend, "package.json"));
const ts = requireFromFrontend("typescript");
const React = requireFromFrontend("react");
const { renderToStaticMarkup } = requireFromFrontend("react-dom/server");
const source = fs.readFileSync(path.join(root, "apps/web/src/features/learning/practice/TaskResult.tsx"), "utf8");
const compiled = ts.transpileModule(source, { compilerOptions: {
  jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020,
} }).outputText;
const component = { exports: {} };
new Function("require", "module", "exports", compiled)(requireFromFrontend, component, component.exports);
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const render = result => renderToStaticMarkup(React.createElement(component.exports.TaskResult,
  { result, isSafeSubmitFeedback: true }));
const success = render(payload.success);
const mismatch = render(payload.mismatch);
assert.match(success, /Задание принято/);
assert.match(success, /100%/);
assert.match(mismatch, /Решение не прошло проверку/);
assert.match(mismatch, /Одна из проверок не пройдена/);
assert.doesNotMatch(mismatch, /Ожидалось|Получено/);
console.log("Core→Web render passed");
