// Load the shipped extension with Pi's actual loader, then execute a read-only operation.
import assert from "node:assert/strict";
import { realpathSync } from "node:fs";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, resolve } from "node:path";
import { pathToFileURL } from "node:url";

const root = resolve(import.meta.dirname, "..");
const piPath = process.env.PI_BIN || resolve(process.env.HOME, ".local/bin/pi");
const piDist = dirname(realpathSync(piPath));
const { loadExtensions } = await import(pathToFileURL(resolve(piDist, "core/extensions/loader.js")));
const extensionPath = resolve(root, "src/formal_english_audit/assets/formal-english-audit.ts");
const loaded = await loadExtensions([extensionPath], root);
assert.deepEqual(loaded.errors, []);
const extension = loaded.extensions[0];
assert(extension.tools.has("formal_english_audit"));
const tool = extension.tools.get("formal_english_audit").definition;
assert.deepEqual(tool.parameters.required, ["operation"]);
assert(tool.description.includes("existing Qwen"));
for (const operation of ["policy", "references"]) {
  const result = await tool.execute("verification-" + operation, { operation }, undefined, undefined, {});
  assert(!result.isError, result.content[0].text);
  const data = JSON.parse(result.content[0].text);
  if (operation === "policy") {
    assert.equal(data.overrides.serial_comma.setting, "either");
    assert.equal(data.authorities.grammar, "CGEL_2002");
  } else assert(Array.isArray(data.documents));
}
if (process.argv[2]) {
  const result = await tool.execute("verification", { operation: "summary", run_id: process.argv[2] }, undefined, undefined, {});
  assert(!result.isError, result.content[0].text);
  const summary = JSON.parse(result.content[0].text);
  assert.equal(summary.run_id, process.argv[2]);
  assert(summary.messages >= 1);
}
const fixture = await mkdtemp(resolve(tmpdir(), "formal-audit-pi-export-"));
const previousBinary = process.env.FORMAL_ENGLISH_AUDIT_BIN;
try {
  const binary = resolve(fixture, "audit-argv.mjs");
  await writeFile(binary, `#!/usr/bin/env node
const args = process.argv.slice(2);
console.log(JSON.stringify(args.includes("--serve")
  ? { report_html: "/tmp/fixture.html", server: { url: "http://127.0.0.1:32100/private-fixture/" } }
  : args));
`, { mode: 0o700 });
  process.env.FORMAL_ENGLISH_AUDIT_BIN = binary;
  for (const [params, expected] of [
    [{ operation: "export", run_id: "fixture", serve: false }, ["export", "fixture"]],
    [{ operation: "export", run_id: "fixture" }, ["export", "fixture"]],
  ]) {
    const result = await tool.execute("verification-export", params, undefined, undefined, {});
    assert.deepEqual(JSON.parse(result.content[0].text), expected);
  }
  const viewer = { operation: "export", run_id: "fixture", serve: true };
  await assert.rejects(tool.execute("verification-headless", viewer, undefined, undefined, {}), /requires interactive Pi/);
  const displayed = [];
  const result = await tool.execute("verification-private-viewer", viewer, undefined, undefined,
    { mode: "tui", ui: { notify: (message) => displayed.push(message) } });
  assert.match(displayed[0], /private-fixture/);
  assert.doesNotMatch(JSON.stringify(result), /private-fixture/);
  assert.deepEqual(JSON.parse(result.content[0].text), { report_html: "/tmp/fixture.html", viewer_started: true });
  await assert.rejects(tool.execute("verification-invalid", { operation: "status", run_id: "fixture", serve: false },
    undefined, undefined, {}), /only available for export/);
} finally {
  if (previousBinary === undefined) delete process.env.FORMAL_ENGLISH_AUDIT_BIN;
  else process.env.FORMAL_ENGLISH_AUDIT_BIN = previousBinary;
  await rm(fixture, { recursive: true, force: true });
}
console.log(JSON.stringify({ ok: true, tool: tool.name, loader: piDist, executedSummary: !!process.argv[2] }));
