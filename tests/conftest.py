from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


def finding(
    start,
    end,
    text,
    replacement,
    rule_id,
    compliance="standard_english_error",
    requires_review=False,
):
    return {
        "start": start,
        "end": end,
        "text": text,
        "replacement": replacement,
        "rule_id": rule_id,
        "compliance": compliance,
        "explanation": "Fixture rule explanation.",
        "requires_review": requires_review,
        "secondary_tags": [],
    }


# A hand-reviewed protocol oracle; never used as a production detector.
ORACLE = {
    "The results shows that I should of checked.": [
        finding(12, 17, "shows", "show", "AGR.SUBJECT_VERB"),
        finding(25, 34, "should of", "should have", "VP.MODAL_PERFECT"),
    ],
    "I can't attend.": [finding(2, 7, "can't", "cannot", "REG.CONTRACTION", "formal_register")],
    "I'm gonna leave.": [
        finding(0, 3, "I'm", "I am", "REG.CONTRACTION", "formal_register"),
        finding(4, 9, "gonna", "going to", "REG.REDUCTION", "formal_register"),
    ],
    "teh word.": [finding(0, 3, "teh", "the", "ORTH.SPELLING")],
    "Hello": [finding(5, 5, "", ".", "STYLE.TERMINAL", "house_style")],
    "😀 The results shows.": [finding(14, 19, "shows", "show", "AGR.SUBJECT_VERB")],
    "He met her her.": [finding(10, 14, " her", "", "LEX.REDUNDANCY")],
    "Please organise it.": [
        finding(7, 15, "organise", "organize", "STYLE.SPELLING", "house_style")
    ],
    "After walking home, the door was open.": [
        finding(
            0, 18, "After walking home", "After I walked home", "MOD.DANGLING", requires_review=True
        )
    ],
}


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("FORMAL_ENGLISH_AUDIT_DATA", str(tmp_path / "state"))
    monkeypatch.setenv("FORMAL_ENGLISH_AUDIT_CONFIG", str(tmp_path / "config.yaml"))
    return tmp_path


@pytest.fixture
def backend_server():
    state = {
        "calls": [],
        "invalid": 0,
        "delay": 0,
        "empty_detection": False,
        "fail_phase": None,
        "protected_fault": False,
        "conflict": False,
        "lt_calls": 0,
        "lt_matches": [],
        "model_delay": 0,
        "model_requests": 0,
        "response_fault": None,
        "compact_bad_id": None,
        "compact_bad_once": False,
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, data, code=200):
            body = json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            state["model_requests"] += 1
            if state["model_delay"]:
                time.sleep(state["model_delay"])
            self.send({"data": [{"id": "fixture-qwen"}]})

        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/v2/check":
                state["lt_calls"] += 1
                self.send({"software": {"version": "fixture"}, "matches": state["lt_matches"]})
                return
            request = json.loads(raw)
            payload = json.loads(request["messages"][1]["content"])
            phase = payload["phase"]
            state["calls"].append(payload)
            if state["delay"]:
                time.sleep(state["delay"])
            if state["fail_phase"] == phase:
                self.send({"error": "test fault"}, 503)
                return
            if state["invalid"]:
                state["invalid"] -= 1
                self.send(
                    {"choices": [{"message": {"content": "not JSON"}, "finish_reason": "stop"}]}
                )
                return
            messages = []
            for target in payload["targets"]:
                findings = json.loads(json.dumps(ORACLE.get(target["original"], [])))
                if state["empty_detection"] and phase == "detection":
                    findings = []
                if state["protected_fault"] and "shows" in target["original"]:
                    index = target["original"].index("shows")
                    findings.append(finding(index, index + 5, "shows", "show", "AGR.SUBJECT_VERB"))
                if state["conflict"] and findings:
                    f = dict(findings[0], replacement="conflicting alternative")
                    findings.append(f)
                messages.append({"message_id": target["message_id"], "findings": findings})
            if state["response_fault"] == "missing":
                messages = []
            elif state["response_fault"] == "duplicate":
                messages.append(messages[0])
            elif state["response_fault"] == "wrongoffset":
                messages[0]["findings"][0]["start"] = 999
            elif state["response_fault"] == "unknown_rule":
                messages[0]["findings"][0]["rule_id"] = "INVENTED.RULE"
            elif state["response_fault"] == "bad_compliance":
                messages[0]["findings"][0]["compliance"] = "standard_english_error"
            elif state["response_fault"] == "bad_citation":
                messages[0]["findings"][0]["source_citations"] = [
                    {"document_id": "CAMBRIDGE_MODALS", "passage_id": 1}
                ]
            if payload.get("wire_format") == "anchored-v1":
                originals = {t["message_id"]: t["original"] for t in payload["targets"]}
                compact_messages = []
                for message in messages:
                    key = message["message_id"]
                    original = originals[key]
                    edits = []
                    for f in message["findings"]:
                        if f["text"]:
                            location = sum(
                                original.startswith(f["text"], i) for i in range(f["start"] + 1)
                            )
                        elif f["start"] == len(original):
                            location = "end"
                        elif f["start"] == 0:
                            location = "start"
                        else:
                            location = ["after", original[: f["start"]], 1]
                        edits.append(
                            [
                                f["rule_id"],
                                f["text"],
                                f["replacement"],
                                location,
                                f["explanation"],
                                f["requires_review"],
                                [],
                                f.get("secondary_tags", []),
                            ]
                        )
                    if key == state["compact_bad_id"] and edits:
                        edits[0][3] = 999
                        if state["compact_bad_once"]:
                            state["compact_bad_id"] = None
                    compact_messages.append([key, edits])
                messages = compact_messages
            self.send(
                {
                    "choices": [
                        {
                            "message": {"content": json.dumps({"messages": messages})},
                            "finish_reason": "length"
                            if state["response_fault"] == "truncated"
                            else "stop",
                        }
                    ]
                }
            )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["url"] = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()
    server.server_close()
    thread.join(timeout=3)


@pytest.fixture
def settings(backend_server):
    from formal_english_audit.config import Settings

    return Settings(
        endpoint=backend_server["url"] + "/v1",
        model="fixture-qwen",
        languagetool_url=backend_server["url"],
        errant=False,
        retries=0,
        timeout=5,
    )
