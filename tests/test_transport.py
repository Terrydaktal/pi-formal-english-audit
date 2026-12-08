import asyncio
import json
import time

import pytest

from formal_english_audit.storage import create_run, get_message, run_dir, status
from formal_english_audit.worker import resume, work


def test_resume_rebinds_transport_for_same_model_and_preserves_passes(
    isolated, settings, backend_server
):
    source = isolated / "fixture.jsonl"
    source.write_text('{"text":"Hello"}\n')
    path = run_dir(create_run(source, settings)["run_id"])
    backend_server["fail_phase"] = "coverage"
    asyncio.run(work(path))
    assert status(path)["status"] == "completed_with_failures"
    with pytest.raises(ValueError, match="different model"):
        resume(path, retry_failed=True, model="different-model")
    backend_server["fail_phase"] = None
    endpoint = backend_server["url"] + "/new-tunnel/v1"
    resume(path, retry_failed=True, endpoint=endpoint, model="fixture-qwen")
    deadline = time.monotonic() + 10
    while status(path)["status"] != "completed" and time.monotonic() < deadline:
        time.sleep(0.05)
    assert get_message(path, 1)["corrected"] == "Hello."
    # Wait for the worker's final export, after it commits completion.
    manifest = {}
    while time.monotonic() < deadline:
        if (path / "manifest.json").exists():
            manifest = json.loads((path / "manifest.json").read_text())
            if manifest.get("settings", {}).get("endpoint") == endpoint:
                break
        time.sleep(0.05)
    assert manifest["settings"]["endpoint"] == endpoint
    assert manifest["transport_history"][0]["from_endpoint"] == settings.endpoint
    assert manifest["transport_history"][0]["to_endpoint"] == endpoint
    assert sum(c["phase"] == "detection" for c in backend_server["calls"]) == 1
