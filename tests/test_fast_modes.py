from __future__ import annotations

import asyncio
import json
import os
import threading
from http.server import ThreadingHTTPServer

import pytest
from playwright.sync_api import sync_playwright

from formal_english_audit.config import Settings, load_assets
from formal_english_audit.protocol import compact_inputs, decode_compact
from formal_english_audit.reports import server_class
from formal_english_audit.storage import create_run, get_message, run_dir, run_info, status
from formal_english_audit.worker import work


def make_run(isolated, settings, texts, **options):
    source = isolated / "fast-messages.jsonl"
    source.write_text("".join(json.dumps({"text": text}) + "\n" for text in texts))
    config = Settings(**dict(settings.model_dump(), **options))
    return run_dir(create_run(source, config)["run_id"])


def test_screened_preserves_records_and_unverified_candidates_without_model(
    isolated, settings, backend_server
):
    texts = ["hello", "I can't attend.", "This is correct.", "`code_only`", ""]
    path = make_run(isolated, settings, texts, mode="screened", model_message_limit=0)
    asyncio.run(work(path))
    state = status(path)
    assert state["status"] == "completed"
    assert state["counts"] == {"complete": 5}
    assert state["screening"]["checker_scanned"] == 5
    assert state["screening"]["selected_for_qwen"] == 0
    assert not backend_server["calls"]
    for key, original in enumerate(texts, 1):
        record = get_message(path, key)
        assert record["original"] == record["corrected"] == original
        assert all(
            f["requires_review"] and f["candidate_status"] == "unverified_checker_candidate"
            for f in record["findings"]
        )
    assert get_message(path, 1)["findings"]
    assert not get_message(path, 4)["findings"]


def test_screened_model_subset_has_separate_coverage(isolated, settings, backend_server):
    path = make_run(isolated, settings, ["Hello"] * 4, mode="screened", model_message_limit=1)
    asyncio.run(work(path))
    state = status(path)
    assert state["status"] == "completed"
    assert state["screening"]["selected_for_qwen"] == 1
    assert state["screening"]["qwen_review_completed"] == 1
    assert state["screening"]["checker_only"] == 3
    assert sum(len(c["targets"]) for c in backend_server["calls"] if c["phase"] == "detection") == 1
    assert sum(get_message(path, i)["corrected"] == "Hello." for i in range(1, 5)) == 1


def test_screened_budget_preserves_candidates_and_labels_deferred_cases(
    isolated, settings, backend_server
):
    backend_server["delay"] = 0.5
    path = make_run(
        isolated,
        settings,
        ["Hello"] * 4,
        mode="screened",
        model_message_limit=4,
        model_time_budget=0.05,
    )
    asyncio.run(work(path))
    state = status(path)
    assert state["status"] == "completed"
    assert state["screening"]["model_deferred_by_budget"] == 4
    assert state["screening"]["qwen_review_completed"] == 0
    assert state["counts"] == {"complete": 4}
    for i in range(1, 5):
        assert (
            get_message(path, i)["findings"][0]["candidate_status"]
            == "unverified_checker_candidate"
        )


@pytest.mark.parametrize("persistent", [False, True])
def test_targeted_retries_only_invalid_message_and_preserves_other_results(
    isolated, settings, backend_server, persistent
):
    backend_server.update(compact_bad_id="1", compact_bad_once=not persistent)
    path = make_run(
        isolated, settings, ["Hello", "teh word."], mode="targeted", batch_size=2, retries=1
    )
    asyncio.run(work(path))
    calls = [c for c in backend_server["calls"] if c["phase"] == "detection"]
    assert [[t["message_id"] for t in c["targets"]] for c in calls] == [["1", "2"], ["1"]]
    assert get_message(path, 2)["corrected"] == "the word."
    assert get_message(path, 2)["status"] == "complete"
    assert get_message(path, 1)["status"] == ("failed" if persistent else "complete")
    assert status(path)["status"] == ("completed_with_failures" if persistent else "completed")


def test_compact_anchors_preserve_unicode_occurrences_insertions_and_source_scope():
    bundle = load_assets(Settings(mode="targeted"))
    target = {
        "message_id": "7",
        "original": "😀 her her",
        "reference_excerpts": [],
        "protected_spans": [],
        "languagetool_candidates": [],
    }
    _, refs = compact_inputs(bundle, [target], "detection", {})
    content = json.dumps(
        {
            "messages": [
                [
                    "7",
                    [
                        ["LEX.REDUNDANCY", "her", "", 2, "Repeated word.", False, [], []],
                        ["STYLE.TERMINAL", "", ".", "end", "Terminal punctuation.", False, [], []],
                    ],
                ]
            ]
        }
    )
    findings = (
        decode_compact(content, [target], bundle["taxonomy"]["rules"], refs).messages[0].findings
    )
    assert (findings[0].start, findings[0].end) == (6, 9)
    assert findings[1].start == findings[1].end == 9
    invalid = content.replace("false, [], []", "false, [999], []", 1)
    with pytest.raises(ValueError, match="reference passage"):
        decode_compact(invalid, [target], bundle["taxonomy"]["rules"], refs)


def test_targeted_empty_records_never_use_model(isolated, settings, backend_server):
    path = make_run(isolated, settings, ["", "  \n"], mode="targeted")
    asyncio.run(work(path))
    assert status(path)["counts"] == {"complete": 2}
    assert not backend_server["calls"]
    assert get_message(path, 1)["passes"]["eligibility"]["method"] == "deterministic"


def test_radiance_audits_receive_distinct_cache_identities(isolated, settings, monkeypatch):
    monkeypatch.setenv("QWEN_RADIANCE_CACHE_ABI", "a" * 64)
    config = dict(mode="targeted", model="qwen3.8-27b-uncensored-mxfp4-public-snapshot-candidate")
    first = make_run(isolated, settings, ["Hello"], **config)
    second = make_run(isolated, settings, ["Hello"], **config)
    one, two = run_info(first)["settings"]["extra_body"], run_info(second)["settings"]["extra_body"]
    assert one["cache_salt"] != two["cache_salt"]
    assert one["kv_transfer_params"]["qwen_snapshot_abi"] == "a" * 64


def test_screened_browser_distinguishes_checker_candidates_from_qwen_reviews(
    isolated, settings, backend_server
):
    path = make_run(
        isolated, settings, ["hello", "This is correct."], mode="screened", model_message_limit=0
    )
    asyncio.run(work(path))
    server = ThreadingHTTPServer(("127.0.0.1", 0), server_class(path, "screened-test"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                executable_path=os.environ.get(
                    "FORMAL_ENGLISH_AUDIT_TEST_BROWSER", "/usr/bin/google-chrome-stable"
                ),
                headless=True,
            )
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(error))
            page.goto(f"http://127.0.0.1:{server.server_port}/screened-test/")
            page.get_by_text("Findings and candidates", exact=True).wait_for()
            assert "Qwen reviewed 0 of 0" in page.locator("#screening").inner_text()
            assert "local-checker coverage only" in page.locator("#screening").inner_text()
            assert not errors
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
