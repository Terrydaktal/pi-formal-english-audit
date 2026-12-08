from __future__ import annotations

import csv
import fcntl
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .config import ASSETS
from .references import coverage_report
from .storage import (
    connect,
    decode_message,
    dumps,
    get_message,
    list_messages,
    run_info,
    status,
    summary,
)


def export(path: Path) -> dict:
    with (path / "export.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _export(path)


def _export(path: Path) -> dict:
    info = run_info(path)
    manifest = {
        "run_id": info["id"],
        "settings": info["settings"],
        "policy": info["bundle"]["policy"],
        "taxonomy_version": info["bundle"]["taxonomy"]["version"],
        "prompt_version": info["bundle"]["prompt_version"],
        "bundle_sha256": info["bundle"]["sha256"],
        "source_sha256": info["source_sha256"],
        "engine_versions": info["engine_versions"],
        "offsets": "zero-based Unicode code points, exclusive end; offsets reference immutable original",
        "correction_policy": "Only unblocked findings not requiring review and not rejected are applied",
        "status": status(path),
        "reference_coverage": coverage_report(info["bundle"]),
    }
    with connect(path) as db:
        db.execute("BEGIN")
        manifest["transport_history"] = [
            dict(json.loads(row[0]), timestamp=row[1])
            for row in db.execute(
                "SELECT detail,created FROM attempts WHERE phase='transport' ORDER BY id"
            )
        ]
        with (path / "messages.jsonl.tmp").open("w", encoding="utf-8") as stream:
            for row in db.execute("SELECT * FROM messages ORDER BY key"):
                message = decode_message(row)
                message["findings"] = [
                    dict(json.loads(r["detail"]), id=r["id"], review_status=r["review_status"])
                    for r in db.execute(
                        "SELECT * FROM findings WHERE message_key=? ORDER BY id", (row["key"],)
                    )
                ]
                message["analysis"] = {
                    r["phase"]: json.loads(r["result"])
                    for r in db.execute("SELECT * FROM passes WHERE message_key=?", (row["key"],))
                }
                message["run_id"] = info["id"]
                message["bundle_sha256"] = info["bundle"]["sha256"]
                stream.write(dumps(message) + "\n")
        os.replace(path / "messages.jsonl.tmp", path / "messages.jsonl")
        fields = [
            "speaker",
            "category",
            "subtype",
            "rule_id",
            "compliance",
            "findings",
            "affected_messages",
            "speaker_words",
            "per_1000_words",
        ]
        with (path / "summary.csv.tmp").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            for row in db.execute("""SELECT m.speaker,f.category,f.subtype,f.rule_id,f.compliance,
              count(*) AS findings,count(DISTINCT f.message_key) AS affected_messages,
              (SELECT coalesce(sum(word_count),0) FROM messages WHERE speaker=m.speaker) AS speaker_words
              FROM findings f JOIN messages m ON m.key=f.message_key WHERE f.review_status!='rejected'
              GROUP BY m.speaker,f.category,f.subtype,f.rule_id,f.compliance ORDER BY findings DESC"""):
                result = dict(row)
                result["per_1000_words"] = (
                    round(1000 * row["findings"] / row["speaker_words"], 3)
                    if row["speaker_words"]
                    else 0
                )
                writer.writerow(result)
        os.replace(path / "summary.csv.tmp", path / "summary.csv")
    (path / "manifest.json.tmp").write_text(json.dumps(manifest, indent=2, ensure_ascii=False))
    os.replace(path / "manifest.json.tmp", path / "manifest.json")
    import yaml

    (path / "rules.yaml.tmp").write_text(
        yaml.safe_dump(info["bundle"]["taxonomy"], sort_keys=False)
    )
    os.replace(path / "rules.yaml.tmp", path / "rules.yaml")
    (path / "references.yaml.tmp").write_text(
        yaml.safe_dump(info["bundle"].get("references", {}), sort_keys=False)
    )
    os.replace(path / "references.yaml.tmp", path / "references.yaml")
    (path / "coverage.json.tmp").write_text(
        json.dumps(coverage_report(info["bundle"], full=True), ensure_ascii=False, indent=2)
    )
    os.replace(path / "coverage.json.tmp", path / "coverage.json")
    shutil.copyfile(ASSETS / "report.html", path / "report.html")
    return {
        "run_id": info["id"],
        "files": {
            name: str(path / name)
            for name in [
                "messages.jsonl",
                "errors.sqlite",
                "summary.csv",
                "report.html",
                "manifest.json",
                "rules.yaml",
                "references.yaml",
                "coverage.json",
            ]
        },
        "view_command": f"formal-english-audit serve {info['id']}",
    }


def server_class(path: Path, token: str):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            url = urlparse(self.path)
            prefix = "/" + token
            if url.path not in {prefix, prefix + "/"} and not url.path.startswith(prefix + "/"):
                self.send_error(404)
                return
            route = url.path[len(prefix) :] or "/"
            params = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                if route == "/":
                    body = (ASSETS / "report.html").read_bytes()
                    mime = "text/html; charset=utf-8"
                else:
                    if route == "/api/summary":
                        result = summary(path)
                    elif route == "/api/coverage":
                        result = coverage_report(run_info(path)["bundle"])
                    elif route == "/api/messages":
                        result = list_messages(path, **params)
                    elif route.startswith("/api/message/"):
                        result = get_message(path, int(route.rsplit("/", 1)[1]))
                    elif route == "/api/facets":
                        with connect(path) as db:
                            result = {
                                "speakers": [
                                    r[0]
                                    for r in db.execute(
                                        "SELECT DISTINCT speaker FROM messages ORDER BY speaker"
                                    )
                                ],
                                "categories": run_info(path)["bundle"]["taxonomy"]["categories"],
                            }
                    else:
                        self.send_error(404)
                        return
                    body = dumps(result).encode()
                    mime = "application/json; charset=utf-8"
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
                )
                self.end_headers()
                self.wfile.write(body)
            except (ValueError, TypeError):
                self.send_error(400, "Invalid query")
            except (BrokenPipeError, ConnectionResetError):
                pass

    return Handler


def serve(path: Path, port: int = 0):
    token = secrets.token_urlsafe(24)
    server = ThreadingHTTPServer(("127.0.0.1", port), server_class(path, token))
    server.daemon_threads = True
    record = {
        "pid": os.getpid(),
        "url": f"http://127.0.0.1:{server.server_port}/{token}/",
        "run_id": path.name,
    }
    (path / "server.json").write_text(dumps(record))
    os.chmod(path / "server.json", 0o600)
    print(dumps(record), flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()


def start_server(path: Path) -> dict:
    import httpx

    file = path / "server.json"
    if file.exists():
        try:
            record = json.loads(file.read_text())
            response = httpx.get(record["url"] + "api/summary", timeout=2, trust_env=False)
            if response.status_code == 200 and response.json()["run_id"] == path.name:
                return record
        except (httpx.HTTPError, ValueError, KeyError):
            pass
        file.unlink(missing_ok=True)
    process = subprocess.Popen(
        [sys.executable, "-m", "formal_english_audit", "_serve", path.name],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if file.exists():
            try:
                return json.loads(file.read_text())
            except ValueError:
                pass
        if process.poll() is not None:
            raise RuntimeError("Report server failed to start")
        time.sleep(0.05)
    raise RuntimeError("Report server startup timed out")
