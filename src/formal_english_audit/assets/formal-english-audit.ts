import { randomUUID } from "node:crypto";
import { homedir } from "node:os";
import { join } from "node:path";
import { Type } from "@earendil-works/pi-ai";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

const maxResultBytes = 24 * 1024;

function boundedResult(result: string, requestedOffset = 0): string {
  if (Buffer.byteLength(result) <= maxResultBytes) return result;
  const value = JSON.parse(result);
  if (!Array.isArray(value?.items)) throw new Error("Audit result was too large. Narrow the query or use the local report.");
  const items = [];
  const offset = Number.isSafeInteger(value.offset) ? value.offset : requestedOffset;
  const page = { ...value, items, offset, next_offset: offset, clipped: true };
  for (const row of value.items) {
    items.push(row);
    page.next_offset = offset + items.length;
    if (Buffer.byteLength(JSON.stringify(page)) > maxResultBytes) {
      items.pop();
      page.next_offset = offset + items.length;
      break;
    }
  }
  if (!items.length) throw new Error("One audit record exceeded the result limit. Use a message text page or the local report.");
  return JSON.stringify(page);
}

export default function (pi: ExtensionAPI) {
  pi.registerTool({
    name: "formal_english_audit",
    label: "Formal English Audit",
    description: "Audit a local chat export using the existing Qwen service and the en-GB-formal policy. CGEL governs grammar, Cambridge Guide to English Usage governs usage, the selected Oxford style reference governs editorial style; inspect policy for its exact title and edition, subject to explicit user overrides. Oxford commas are optional: preserve their presence or absence. Inspect policy coverage or search local references first; previews are partial and do not imply possession of full books. Start a persistent job with run; poll, resume, cancel, list messages, retrieve findings or export a local report. Use review to record an authorised decision about a finding. Never claim exhaustive detection. Only run an audit when the user requests it. Do not feed whole histories into this conversation.",
    parameters: Type.Object({
      operation: Type.Union(["run", "status", "resume", "cancel", "get_errors", "get_message", "messages", "review", "summary", "export", "policy", "references"].map(v => Type.Literal(v))),
      input: Type.Optional(Type.String({ description: "Absolute export path, required for run" })),
      run_id: Type.Optional(Type.String({ description: "Required for job operations; optional for policy and as a reserved lowercase 32-digit hex ID for run." })),
      message_key: Type.Optional(Type.Integer({ minimum: 1 })),
      text_field: Type.Optional(Type.Union([Type.Literal("original"), Type.Literal("corrected")])),
      text_offset: Type.Optional(Type.Integer({ minimum: 0, description: "Unicode code-point offset for get_message." })),
      text_limit: Type.Optional(Type.Integer({ minimum: 1, maximum: 3500, description: "Maximum characters in a get_message page." })),
      finding_id: Type.Optional(Type.Integer({ minimum: 1, description: "Finding ID returned by get_errors. Required for review." })),
      decision: Type.Optional(Type.Union([Type.Literal("accepted"), Type.Literal("rejected")])),
      reason: Type.Optional(Type.String({ minLength: 1, description: "Reason for a review decision." })),
      mode: Type.Optional(Type.Union([Type.Literal("exhaustive"), Type.Literal("standard"), Type.Literal("targeted"), Type.Literal("screened")], { description: "targeted: Qwen on all nonempty messages; screened: local checkers on all messages with a bounded Qwen subset and explicit coverage" })),
      batch_size: Type.Optional(Type.Integer({ minimum: 1, maximum: 128 })),
      concurrency: Type.Optional(Type.Integer({ minimum: 1, maximum: 8 })),
      model_message_limit: Type.Optional(Type.Integer({ minimum: 0, maximum: 1000000 })),
      model_time_budget: Type.Optional(Type.Number({ minimum: 0.05, maximum: 604800 })),
      policy: Type.Optional(Type.String({ description: "Profile ID or absolute YAML path" })),
      format: Type.Optional(Type.Union(["auto", "json", "jsonl", "csv", "text", "chatgpt"].map(v => Type.Literal(v)))),
      limit: Type.Optional(Type.Integer({ minimum: 1, maximum: 100 })),
      offset: Type.Optional(Type.Integer({ minimum: 0 })),
      category: Type.Optional(Type.String()),
      subtype: Type.Optional(Type.String()),
      rule_id: Type.Optional(Type.String()),
      speaker: Type.Optional(Type.String()),
      compliance: Type.Optional(Type.String()),
      review_status: Type.Optional(Type.String()),
      conversation_id: Type.Optional(Type.String()),
      status: Type.Optional(Type.String({ description: "Filter messages by audit status." })),
      date_from: Type.Optional(Type.String({ description: "Inclusive lower bound in the same timestamp format as the source." })),
      date_to: Type.Optional(Type.String({ description: "Inclusive upper bound in the same timestamp format as the source." })),
      retry_failed: Type.Optional(Type.Boolean()),
      source_id: Type.Optional(Type.String({ description: "Reference catalogue source ID" })),
      query: Type.Optional(Type.String({ description: "Search reference, message or finding text." })),
      serve: Type.Optional(Type.Boolean({ description: "For export in interactive Pi, open a local viewer and display its link to the user. Defaults to false." })),
    }),
    async execute(_toolCallId, params, signal, onUpdate, ctx) {
      const binary = process.env.FORMAL_ENGLISH_AUDIT_BIN || join(homedir(), ".local/bin/formal-english-audit");
      if (params.serve !== undefined && params.operation !== "export") throw new Error("serve is only available for export");
      if (params.serve === true && ctx.mode !== "tui") throw new Error("The private report viewer requires interactive Pi");
      const args = [params.operation];
      let runId: string | undefined;
      if (params.operation === "run") {
        if (!params.input) throw new Error("run requires input");
        runId = params.run_id ?? randomUUID().replaceAll("-", "");
        if (!/^[a-f0-9]{32}$/.test(runId)) throw new Error("Invalid run ID");
        args.push(params.input, "--run-id", runId);
        // The launcher creates a per-session SSH forward. Reuse that session's endpoint.
        if (ctx.model?.baseUrl && ctx.model?.id) args.push("--endpoint", ctx.model.baseUrl, "--model", ctx.model.id);
        if (params.mode) args.push("--mode", params.mode);
        if (params.policy) args.push("--policy", params.policy);
        if (params.format) args.push("--format", params.format);
        if (params.batch_size) args.push("--batch-size", String(params.batch_size));
        if (params.concurrency) args.push("--concurrency", String(params.concurrency));
        if (params.model_message_limit !== undefined) args.push("--model-message-limit", String(params.model_message_limit));
        if (params.model_time_budget !== undefined) args.push("--model-time-budget", String(params.model_time_budget));
      } else if (params.operation === "policy") {
        if (params.policy) args.push("--policy", params.policy);
        if (params.run_id) args.push("--run-id", params.run_id);
        if (params.rule_id) args.push("--rule-id", params.rule_id);
      } else if (params.operation === "references") {
        if (params.source_id) args.push("--source-id", params.source_id);
        if (params.query) args.push("--query", params.query);
        if (params.limit !== undefined) args.push("--limit", String(params.limit));
      } else {
        if (!params.run_id) throw new Error("operation requires run_id");
        args.push(params.run_id);
      }
      if (params.operation === "get_message") {
        if (!params.message_key) throw new Error("get_message requires message_key");
        args.push(String(params.message_key), "--text-field", params.text_field ?? "original",
          "--text-offset", String(params.text_offset ?? 0), "--text-limit", String(params.text_limit ?? 3500));
      }
      if (params.operation === "review") {
        if (!params.finding_id || !params.decision || !params.reason?.trim()) {
          throw new Error("review requires finding_id, decision, and a nonempty reason");
        }
        args.push(String(params.finding_id), params.decision, `--reason=${params.reason}`);
      }
      if (params.operation === "get_errors" || params.operation === "messages") {
        args.push("--limit", String(Math.min(params.limit ?? 10, 25)));
        args.push("--offset", String(params.offset ?? 0));
        for (const key of ["category", "subtype", "rule_id", "speaker", "compliance",
          "review_status", "conversation_id", "status", "date_from", "date_to", "query"] as const) {
          if (params[key] === undefined) continue;
          const flag = key === "query" ? "q" : key.replaceAll("_", "-");
          args.push(`--${flag}=${params[key]}`);
        }
      }
      if (params.operation === "resume") {
        if (ctx.model?.baseUrl && ctx.model?.id) args.push("--endpoint", ctx.model.baseUrl, "--model", ctx.model.id);
        if (params.retry_failed) args.push("--retry-failed");
        if (params.message_key) args.push("--message-key", String(params.message_key));
      }
      if (params.operation === "export" && params.serve === true) args.push("--serve");
      const longOperation = params.operation === "run" || params.operation === "export";
      if (longOperation) onUpdate?.({ content: [{ type: "text", text: params.operation === "run"
        ? `Importing the audit source for run ${runId}.`
        : "Building the local audit report." }], details: runId ? { run_id: runId } : {} });
      const result = await pi.exec(binary, args, { signal, timeout: longOperation ? 300_000 : 30_000 });
      if (signal?.aborted || result.killed) {
        throw new Error(runId ? `Import command stopped. Check status for run ${runId} before retrying.`
          : "Audit command was cancelled or timed out. Check the audit status before retrying.");
      }
      if (result.code !== 0) throw new Error(result.stderr.trim() || `Audit command failed (exit ${result.code})`);
      if (params.operation === "export" && params.serve === true) {
        const { server, ...report } = JSON.parse(result.stdout);
        if (typeof server?.url !== "string") throw new Error("The report viewer did not return a local link");
        ctx.ui.notify(`Audit report viewer: ${server.url}`, "info");
        return { content: [{ type: "text", text: boundedResult(JSON.stringify({ ...report, viewer_started: true })) }], details: {} };
      }
      return { content: [{ type: "text", text: boundedResult(result.stdout, params.offset) }], details: {} };
    },
  });
}
