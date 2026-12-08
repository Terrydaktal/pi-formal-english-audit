from __future__ import annotations

import asyncio
import csv
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import ORACLE

from formal_english_audit.storage import (
    connect,
    create_run,
    get_errors,
    get_message,
    list_messages,
    run_dir,
    status,
    summary,
)
from formal_english_audit.worker import cancel, resume, spawn_worker, work


def make_run(tmp_path, settings, texts):
    source = tmp_path / "fixture.jsonl"
    source.write_text(
        "".join(
            json.dumps({"id": str(i), "text": text, "speaker": "user" if i % 2 else "assistant"})
            + "\n"
            for i, text in enumerate(texts, 1)
        )
    )
    return run_dir(create_run(source, settings)["run_id"])


def wait_for(predicate, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.05)
    raise AssertionError("Observable condition did not occur before deadline")


def test_full_pipeline_all_classes_and_reports(isolated, settings, backend_server):
    texts = list(ORACLE) + ["This is correct.", 'Quoted: "He goes." and `foo_bar`.', ""]
    path = make_run(isolated, settings, texts)
    asyncio.run(work(path))
    s = summary(path)
    assert s["status"] == "completed"
    assert s["messages"] == len(texts)
    assert s["findings"] == 11
    assert s["needs_review"] == 1
    assert {g["compliance"] for g in s["distribution"]} == {
        "standard_english_error",
        "formal_register",
        "house_style",
    }
    expected = [
        "The results show that I should have checked.",
        "I cannot attend.",
        "I am going to leave.",
        "the word.",
        "Hello.",
        "😀 The results show.",
        "He met her.",
        "Please organize it.",
        "After walking home, the door was open.",
    ]
    records = [json.loads(line) for line in (path / "messages.jsonl").read_text().splitlines()]
    assert [r["corrected"] for r in records[:9]] == expected
    assert records[-1]["original"] == ""
    assert all(len(r["analysis"]) == 6 for r in records)
    assert all("qwen:verification" in f["provenance"] for r in records for f in r["findings"])
    with (path / "summary.csv").open() as stream:
        assert sum(int(r["findings"]) for r in csv.DictReader(stream)) == 11
    assert (path / "report.html").stat().st_size < 20000
    assert json.loads((path / "manifest.json").read_text())["offsets"].startswith(
        "zero-based Unicode"
    )
    # Every target, including initially clean messages, is analysed in coverage.
    phases = {
        p: sum(len(c["targets"]) for c in backend_server["calls"] if c["phase"] == p)
        for p in ["detection", "coverage", "verification"]
    }
    assert phases == dict.fromkeys(phases, len(texts))
    assert "proposals" not in next(c for c in backend_server["calls"] if c["phase"] == "coverage")


def test_second_pass_finds_initially_missed_errors(isolated, settings, backend_server):
    backend_server["empty_detection"] = True
    path = make_run(isolated, settings, ["Hello"])
    asyncio.run(work(path))
    m = get_message(path, 1)
    assert m["passes"]["detection"] == []
    assert m["corrected"] == "Hello."
    assert m["findings"][0]["provenance"] == ["qwen:coverage", "qwen:verification"]


def test_protected_and_conflicting_edits_never_applied(isolated, settings, backend_server):
    backend_server["protected_fault"] = True
    path = make_run(isolated, settings, ['"He shows."'])
    asyncio.run(work(path))
    m = get_message(path, 1)
    assert m["corrected"] == m["original"]
    assert m["findings"][0]["blocked_reason"] == "protected_span"
    backend_server["protected_fault"] = False
    backend_server["conflict"] = True
    path = make_run(isolated, settings, ["I can't attend."])
    asyncio.run(work(path))
    m = get_message(path, 1)
    assert m["corrected"] == m["original"] and len(m["findings"]) == 2


def test_invalid_structured_output_recorded_and_retried(isolated, settings, backend_server):
    settings.retries = 1
    backend_server["invalid"] = 1
    path = make_run(isolated, settings, ["Hello"])
    asyncio.run(work(path))
    assert status(path)["status"] == "completed"
    with connect(path) as db:
        attempts = db.execute(
            "SELECT outcome,detail FROM attempts WHERE phase='detection' ORDER BY id"
        ).fetchall()
    assert [r[0] for r in attempts] == ["failed", "success"]
    assert "Hello" not in attempts[0][1]


def test_resume_preserves_finished_analysis_passes(isolated, settings, backend_server):
    backend_server["fail_phase"] = "coverage"
    path = make_run(isolated, settings, ["Hello"])
    asyncio.run(work(path))
    assert status(path)["status"] == "completed_with_failures"
    assert get_message(path, 1)["passes"]["detection"]
    backend_server["fail_phase"] = None
    spawned = resume(path, retry_failed=True)
    wait_for(lambda: status(path)["status"] == "completed")
    assert sum(c["phase"] == "detection" for c in backend_server["calls"]) == 1
    assert get_message(path, 1)["corrected"] == "Hello."
    assert spawned["spawned_pid"] != os.getpid()


def test_cancel_detached_worker_and_resume(isolated, settings, backend_server):
    backend_server["delay"] = 1
    path = make_run(isolated, settings, ["Hello", "This is correct."])
    spawned = spawn_worker(path)
    try:
        wait_for(lambda: backend_server["calls"])
        cancel(path)
        wait_for(lambda: status(path)["status"] == "cancelled")
        assert status(path)["counts"].get("processing", 0) == 0
        backend_server["delay"] = 0
        resume(path)
        wait_for(lambda: status(path)["status"] == "completed")
        assert get_message(path, 1)["corrected"] == "Hello."
    finally:
        try:
            os.kill(spawned["spawned_pid"], signal.SIGTERM)
        except ProcessLookupError:
            pass


def test_cancel_during_backend_preflight(isolated, settings, backend_server):
    backend_server["model_delay"] = 3
    path = make_run(isolated, settings, ["Hello"])
    spawned = spawn_worker(path)
    try:
        wait_for(lambda: backend_server["model_requests"] > 0)
        cancel(path)
        wait_for(lambda: status(path)["status"] == "cancelled", timeout=1.5)
        assert not backend_server["calls"]
    finally:
        try:
            os.kill(spawned["spawned_pid"], signal.SIGTERM)
        except ProcessLookupError:
            pass


def test_crashed_worker_recovers_without_repeating_completed_pass(
    isolated, settings, backend_server
):
    settings.batch_size = 1
    backend_server["delay"] = 0.25
    path = make_run(isolated, settings, ["Hello", "This is correct."])
    spawned = spawn_worker(path)
    try:
        wait_for(lambda: get_message(path, 1)["passes"].get("detection") is not None)
        os.kill(spawned["spawned_pid"], signal.SIGKILL)
        wait_for(lambda: status(path)["status"] == "interrupted")
        resume(path)
        wait_for(lambda: status(path)["status"] == "completed")
        detections = [
            t["message_id"]
            for c in backend_server["calls"]
            if c["phase"] == "detection"
            for t in c["targets"]
        ]
        assert detections.count("1") == 1
    finally:
        try:
            os.kill(spawned["spawned_pid"], signal.SIGTERM)
        except ProcessLookupError:
            pass


def test_standard_mode_filters_and_cli(isolated, settings):
    settings.mode = "standard"
    path = make_run(isolated, settings, ["Hello", "This is correct."])
    asyncio.run(work(path))
    assert get_message(path, 1)["passes"].keys() == {
        "languagetool",
        "references",
        "detection",
        "errant",
    }
    assert list_messages(path, q="Hello")["total"] == 1
    assert list_messages(path, category="editorial")["total"] == 1
    assert get_errors(path, compliance="house_style")["total"] == 1
    command = [str(Path(sys.executable).parent / "formal-english-audit"), "summary", path.name]
    result = subprocess.run(command, cwd=isolated, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["affected_messages"] == 1


def test_oversize_not_truncated_and_remote_blocked(isolated, settings):
    from formal_english_audit.config import Settings

    settings.max_input_chars = 256
    path = make_run(isolated, settings, ["x" * 257])
    asyncio.run(work(path))
    assert get_message(path, 1)["status"] == "failed"
    assert "Nothing was truncated" in get_message(path, 1)["failure"]
    with pytest.raises(ValueError, match="Remote endpoints"):
        Settings(endpoint="https://example.com/v1")
