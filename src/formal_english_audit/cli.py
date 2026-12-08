from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import yaml

from . import __version__
from .annotations import apply_edits, overlap, touches_protected
from .backends import Backends, safe_failure
from .config import Settings, config_path, discover_endpoints, load_assets, load_settings
from .reports import export, serve, start_server
from .storage import (
    connect,
    create_run,
    dumps,
    get_errors,
    get_message,
    get_message_text,
    list_messages,
    run_dir,
    status,
    summary,
)
from .worker import cancel, resume, spawn_worker, work


def add_settings(parser):
    for flag in ["endpoint", "model", "policy", "mode"]:
        parser.add_argument("--" + flag)
    for flag in [
        "batch-size",
        "concurrency",
        "retries",
        "max-input-chars",
        "max-tokens",
        "model-message-limit",
    ]:
        parser.add_argument("--" + flag, type=int)
    parser.add_argument("--timeout", type=float)
    parser.add_argument(
        "--model-time-budget",
        type=float,
        help="Screened-mode model wall-time budget in seconds, starting after the local scan",
    )
    parser.add_argument(
        "--extra-body", type=json.loads, help="JSON object of backend-specific request parameters"
    )
    parser.add_argument(
        "--no-languagetool", dest="languagetool_url", action="store_const", const=""
    )
    parser.add_argument("--languagetool-url")
    parser.add_argument("--no-errant", dest="errant", action="store_false", default=None)
    parser.add_argument("--response-format", choices=["json_object", "json_schema", "none"])


def settings_from(args):
    fields = {k: v for k, v in vars(args).items() if k in Settings.model_fields and v is not None}
    if fields.get("languagetool_url") == "":
        fields["languagetool_url"] = None
        values = load_settings().model_dump()
        values.update(fields)
        return Settings(**values)
    return load_settings(fields)


def filters_from(args):
    return {
        k: v
        for k, v in vars(args).items()
        if k
        in {
            "limit",
            "offset",
            "speaker",
            "category",
            "subtype",
            "rule_id",
            "compliance",
            "review_status",
            "conversation_id",
            "q",
            "status",
            "date_from",
            "date_to",
        }
        and v is not None
    }


def review(path: Path, finding_id: int, decision: str, reason: str):
    with connect(path) as db:
        row = db.execute("SELECT * FROM findings WHERE id=?", (finding_id,)).fetchone()
        if row is None:
            raise ValueError("Finding does not exist")
        message_key = row["message_key"]
        finding = json.loads(row["detail"])
        if decision == "accepted":
            protected = json.loads(
                db.execute("SELECT protected FROM messages WHERE key=?", (message_key,)).fetchone()[
                    0
                ]
            )
            active = [
                json.loads(r[0])
                for r in db.execute(
                    "SELECT detail FROM findings WHERE message_key=? AND id!=? AND review_status!='rejected'",
                    (message_key, finding_id),
                )
            ]
            if touches_protected(finding, protected) or any(overlap(finding, f) for f in active):
                raise ValueError(
                    "Blocked findings cannot be applied; reject conflicting alternatives first or revise source protection in a new audit"
                )
            finding["blocked_reason"] = None
        finding["review_status"] = decision
        if decision == "accepted":
            finding["requires_review"] = False
        import time

        db.execute(
            "UPDATE findings SET detail=?,review_status=? WHERE id=?",
            (dumps(finding), decision, finding_id),
        )
        db.execute(
            "INSERT INTO review_decisions(finding_id,decision,reason,created) VALUES(?,?,?,?)",
            (finding_id, decision, reason, time.time()),
        )
        findings = [
            json.loads(r[0])
            for r in db.execute("SELECT detail FROM findings WHERE message_key=?", (message_key,))
        ]
        original = db.execute(
            "SELECT original FROM messages WHERE key=?", (message_key,)
        ).fetchone()[0]
        corrected = apply_edits(original, findings)
        db.execute("UPDATE messages SET corrected=? WHERE key=?", (corrected, message_key))
        db.commit()
    return {
        "finding_id": finding_id,
        "decision": decision,
        "message_key": message_key,
        "exports": "Run export to refresh JSONL/CSV snapshots; the browser uses the current database",
    }


def build_parser():
    parser = argparse.ArgumentParser(
        prog="formal-english-audit",
        description="Audit formal written British English using your existing Qwen service.",
        epilog="Local-only by default. Reports preserve originals, individual findings and minimal corrections. See README.md for formats and policy details.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("run", help="Import an export and start a persistent audit worker")
    p.add_argument("input", type=Path)
    p.add_argument("--run-id", help="Reserve this 32-character lowercase hex ID before import")
    p.add_argument(
        "--format", choices=["auto", "json", "jsonl", "csv", "text", "chatgpt"], default="auto"
    )
    add_settings(p)
    p.add_argument("--foreground", action="store_true")
    for name in [
        "status",
        "summary",
        "cancel",
        "export",
        "resume",
        "get_message",
        "get_errors",
        "messages",
        "serve",
        "review",
        "_worker",
        "_serve",
    ]:
        p = commands.add_parser(name)
        p.add_argument("run_id")
        if name == "resume":
            p.add_argument("--retry-failed", action="store_true")
            p.add_argument("--message-key", action="append", type=int)
            p.add_argument(
                "--endpoint", help="Replacement transport for the same model; change is recorded"
            )
            p.add_argument("--model", help="Must match the run's original model ID")
        if name == "get_message":
            p.add_argument("message_key", type=int)
            p.add_argument("--text-field", choices=["original", "corrected"], default="original")
            p.add_argument("--text-offset", type=int, default=0)
            p.add_argument("--text-limit", type=int)
        if name in {"get_errors", "messages"}:
            p.add_argument("--limit", type=int, default=25)
            p.add_argument("--offset", type=int, default=0)
            for flag in [
                "speaker",
                "category",
                "subtype",
                "rule-id",
                "compliance",
                "review-status",
                "conversation-id",
                "q",
                "status",
                "date-from",
                "date-to",
            ]:
                p.add_argument("--" + flag)
        if name == "serve":
            p.add_argument("--port", type=int, default=0)
            p.add_argument("--background", action="store_true")
        if name == "export":
            p.add_argument("--serve", action="store_true")
        if name == "review":
            p.add_argument("finding_id", type=int)
            p.add_argument("decision", choices=["accepted", "rejected"])
            p.add_argument("--reason", required=True)
    p = commands.add_parser("doctor", help="Discover endpoints or check configured dependencies")
    p.add_argument("--discover", action="store_true")
    add_settings(p)
    p = commands.add_parser("configure", help="Write an explicit local settings file")
    add_settings(p)
    p = commands.add_parser("install", help="Install CLI and Pi extension symlinks")
    p.add_argument("--pi-agent-dir", type=Path)
    p = commands.add_parser("setup-languagetool", help="Install a local LanguageTool user service")
    p.add_argument(
        "--archive", type=Path, required=True, help="Downloaded official LanguageTool 6.6 ZIP"
    )
    p = commands.add_parser("policy", help="Inspect authorities, overrides and reference coverage")
    p.add_argument("--policy")
    p.add_argument("--run-id", help="Inspect a run's immutable policy snapshot")
    p.add_argument("--rule-id")
    p.add_argument("--full", action="store_true")
    p = commands.add_parser("references", help="List local sources or search their indexed text")
    p.add_argument("--source-id")
    p.add_argument("--query")
    p.add_argument("--limit", type=int, default=3)
    p = commands.add_parser(
        "reference-add", help="Index an accessible, lawfully obtained reference"
    )
    p.add_argument("input", type=Path)
    p.add_argument("--source-id", required=True)
    p.add_argument("--extent", choices=["preview", "frontmatter", "full"], default="preview")
    p.add_argument("--url", default="")
    p.add_argument(
        "--text-provenance", type=Path, help="JSON file describing OCR or other text preparation"
    )
    return parser


async def doctor(settings):
    backend = Backends(settings, load_assets(settings))
    try:
        return {
            "ok": True,
            "endpoint": settings.endpoint,
            "model": settings.model,
            "engines": await backend.preflight(),
        }
    finally:
        await backend.close()


def dispatch(args):
    command = args.command
    if command == "policy":
        from .references import coverage_report
        from .storage import run_info

        bundle = (
            run_info(run_dir(args.run_id))["bundle"]
            if args.run_id
            else load_assets(settings_from(args))
        )
        return coverage_report(bundle, args.full, args.rule_id)
    if command in {"references", "reference-add"}:
        from .source_library import add_document, list_documents, search

        catalogue = load_assets(load_settings())["references"]
        if command == "reference-add":
            provenance = (
                json.loads(args.text_provenance.read_text()) if args.text_provenance else None
            )
            return add_document(
                args.input, args.source_id, catalogue, args.extent, args.url, provenance
            )
        if args.source_id and args.source_id not in catalogue["sources"]:
            raise ValueError("Unknown reference source ID")
        if args.query:
            return {"passages": search(args.query, args.source_id, args.limit)}
        return {
            "documents": [
                d
                for d in list_documents()
                if not args.source_id or d["source_id"] == args.source_id
            ],
            "sources": {
                key: value
                for key, value in catalogue["sources"].items()
                if not args.source_id or key == args.source_id
            },
        }
    if command == "doctor":
        if args.discover:
            return {"endpoints": asyncio.run(discover_endpoints())}
        return asyncio.run(doctor(settings_from(args)))
    if command == "configure":
        settings = settings_from(args)
        path = config_path()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text(yaml.safe_dump(settings.model_dump(), sort_keys=False))
        os.chmod(path, 0o600)
        return {"config": str(path), "settings": settings.model_dump()}
    if command == "install":
        from .install import install

        return install(args.pi_agent_dir)
    if command == "setup-languagetool":
        from .install import install_languagetool

        return install_languagetool(args.archive)
    if command == "run":
        result = create_run(args.input, settings_from(args), args.format, args.run_id)
        if result["status"] != "queued":
            return result
        path = run_dir(result["run_id"])
        if args.foreground:
            asyncio.run(work(path))
            return summary(path)
        return spawn_worker(path)
    path = run_dir(args.run_id)
    if command == "_worker":
        asyncio.run(work(path))
        return None
    if command in {"serve", "_serve"}:
        if getattr(args, "background", False):
            return start_server(path)
        serve(path, getattr(args, "port", 0))
        return None
    if command == "resume":
        return resume(path, args.retry_failed, args.message_key, args.endpoint, args.model)
    if command == "export":
        result = export(path)
        if args.serve:
            result["server"] = start_server(path)
        return result
    if command == "get_message":
        if args.text_limit is not None:
            return get_message_text(path, args.message_key, args.text_field, args.text_offset, args.text_limit)
        if args.text_offset or args.text_field != "original":
            raise ValueError("Text offset and field selection require --text-limit")
        return get_message(path, args.message_key)
    if command == "get_errors":
        return get_errors(path, **filters_from(args))
    if command == "messages":
        return list_messages(path, **filters_from(args))
    if command == "review":
        return review(path, args.finding_id, args.decision, args.reason)
    return {"status": status, "summary": summary, "cancel": cancel}[command](path)


def main():
    os.umask(0o077)
    args = build_parser().parse_args()
    try:
        result = dispatch(args)
        if result is not None:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.command == "run" and args.foreground and result.get("status") != "completed":
            return 1
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        message = (
            str(exc)
            if isinstance(exc, (ValueError, RuntimeError, FileNotFoundError))
            else safe_failure(exc)
        )
        print(json.dumps({"error": message}, ensure_ascii=False), file=sys.stderr)
        return 1
