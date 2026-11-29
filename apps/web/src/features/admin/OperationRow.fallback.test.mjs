import assert from "node:assert/strict";
import test from "node:test";
import fs from "node:fs";
import { createRequire } from "node:module";
import ts from "typescript";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

const source = fs.readFileSync(new URL("./OperationRow.tsx", import.meta.url), "utf8");
const code = ts.transpileModule(source, {compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020}}).outputText;
const output = {exports: {}};
new Function("require", "module", "exports", code)(createRequire(import.meta.url), output, output.exports);
test("missing reason uses reviewed fallback text", () => {
  const item = {command_id:"id", actor_id:1, action:"quota.grant", course_id:null, reason:null, created_at:"2026-11-15T10:00:00Z", anonymized:false};
  const html = renderToStaticMarkup(React.createElement(output.exports.OperationRow, {item}));
  assert.match(html, /Причина (недоступна|не указана)/);
});
