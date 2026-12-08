"""Exercise the installed wheel without a real LLM or repository imports."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import formal_english_audit


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.send({"data": [{"id": "release-fixture"}]})

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        data = json.loads(request["messages"][1]["content"])
        messages = [
            {
                "message_id": target["message_id"],
                "findings": [
                    {
                        "start": 12,
                        "end": 17,
                        "text": "shows",
                        "replacement": "show",
                        "rule_id": "AGR.SUBJECT_VERB",
                        "compliance": "standard_english_error",
                        "explanation": "Plural subject requires the plural verb.",
                        "requires_review": False,
                    }
                ],
            }
            for target in data["targets"]
        ]
        self.send(
            {
                "choices": [
                    {
                        "message": {"content": json.dumps({"messages": messages})},
                        "finish_reason": "stop",
                    }
                ]
            }
        )


def main():
    wheel = Path(
        sys.argv[1]
        if len(sys.argv) > 1
        else Path(__file__).parent.parent / "dist/formal_english_audit-0.1.0-py3-none-any.whl"
    ).resolve(strict=True)
    installed_root = Path(formal_english_audit.__file__).resolve().parent
    with zipfile.ZipFile(wheel) as archive:
        for name in archive.namelist():
            if name.startswith("formal_english_audit/") and not name.endswith("/"):
                installed = installed_root / name.removeprefix("formal_english_audit/")
                assert installed.read_bytes() == archive.read(name), (
                    f"Installed artifact differs from wheel: {name}"
                )
    with wheel.open("rb") as stream:
        wheel_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    report_pid = None
    try:
        with tempfile.TemporaryDirectory(prefix="formal-audit-release-") as temporary:
            root = Path(temporary)
            env = dict(
                os.environ,
                FORMAL_ENGLISH_AUDIT_DATA=str(root / "data"),
                FORMAL_ENGLISH_AUDIT_CONFIG=str(root / "config.yaml"),
            )
            env.pop("FORMAL_ENGLISH_AUDIT_ENDPOINT", None)
            env.pop("FORMAL_ENGLISH_AUDIT_MODEL", None)

            def cli(*args):
                command = [sys.executable, "-m", "formal_english_audit", *args]
                result = subprocess.run(
                    command, cwd=root, env=env, text=True, capture_output=True, timeout=30
                )
                assert result.returncode == 0, result.stderr
                return json.loads(result.stdout)

            source = root / "input.jsonl"
            source.write_text('{"id":"release","speaker":"user","text":"The results shows."}\n')
            result = cli(
                "run",
                str(source),
                "--foreground",
                "--no-languagetool",
                "--no-errant",
                "--endpoint",
                f"http://127.0.0.1:{server.server_port}/v1",
                "--model",
                "release-fixture",
            )
            assert result["status"] == "completed" and result["findings"] == 1
            run = result["run_id"]
            message = cli("get_message", run, "1")
            assert message["original"] == "The results shows."
            assert message["corrected"] == "The results show."
            assert set(message["passes"]) == {
                "detection",
                "coverage",
                "verification",
                "languagetool",
                "references",
                "errant",
            }
            files = cli("export", run, "--serve")
            report_pid = files["server"]["pid"]
            url = files["server"]["url"]
            with urllib.request.urlopen(url + "api/messages?limit=25", timeout=5) as response:
                page = json.load(response)
            assert page["items"][0]["corrected"] == "The results show."
            jsonl = Path(files["files"]["messages.jsonl"])
            assert json.loads(jsonl.read_text())["original"] == "The results shows."
            installed = Path(formal_english_audit.__file__).resolve()
            assert "site-packages" in str(installed), installed
            print(
                json.dumps(
                    {
                        "ok": True,
                        "artifact": str(installed),
                        "wheel_sha256": wheel_sha256,
                        "messages": 1,
                        "findings": 1,
                        "checks": [
                            "installed CLI",
                            "all analysis passes",
                            "source preservation",
                            "correction",
                            "exports",
                            "report API",
                        ],
                    }
                )
            )
    finally:
        if report_pid:
            try:
                os.kill(report_pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


if __name__ == "__main__":
    main()
