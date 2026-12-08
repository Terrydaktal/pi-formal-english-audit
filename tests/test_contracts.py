from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

import pytest

from formal_english_audit.backends import Backends
from formal_english_audit.cli import build_parser, dispatch, review
from formal_english_audit.config import Settings, load_assets, load_settings
from formal_english_audit.install import symlink
from formal_english_audit.reports import export
from formal_english_audit.storage import create_run, get_errors, get_message, run_dir, status
from formal_english_audit.worker import cancel, resume, work


def run_fixture(isolated, settings, text):
    path = isolated / "input.jsonl"
    path.write_text(json.dumps({"text": text}) + "\n")
    directory = run_dir(create_run(path, settings)["run_id"])
    asyncio.run(work(directory))
    return directory


def test_cli_inventory_covers_command_and_option_registry():
    inventory = json.loads(
        (Path(__file__).parent.parent / "verification-inventory.json").read_text()
    )
    parser = build_parser()
    commands = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    assert set(commands.choices) == set(inventory["commands"])
    for name, command in commands.choices.items():
        actual = {
            a.option_strings[0] if a.option_strings else a.dest
            for a in command._actions
            if a.dest != "help"
        }
        assert actual == set(inventory["commands"][name]), name


def test_message_text_pages_preserve_unicode_and_leave_full_cli_result_available(isolated):
    source = isolated / "input.jsonl"
    original = "a🧪é" * 3000
    source.write_text(json.dumps({"text": original}) + "\n")
    run_id = create_run(source, Settings())["run_id"]
    parser = build_parser()
    args = ["get_message", run_id, "1"]
    page = dispatch(parser.parse_args([*args, "--text-limit", "2999", "--text-offset", "2"]))
    assert page["text"] == original[2:3001]
    assert page["next_text_offset"] == 3001
    assert page["text_length"] == len(original)
    assert not {"metadata", "passes", "findings"} & page.keys()
    assert dispatch(parser.parse_args(args))["original"] == original


def test_reserved_run_id_reopens_after_interrupted_import(isolated, monkeypatch):
    source = isolated / "input.jsonl"
    source.write_text('{"text":"Sample record"}\n')
    run_id = "1" * 32

    def interrupt(snapshot, _format):
        assert snapshot.read_bytes() == source.read_bytes()
        assert status(run_dir(run_id))["status"] == "importing"
        raise KeyboardInterrupt

    monkeypatch.setattr("formal_english_audit.storage.iter_messages", interrupt)
    with pytest.raises(KeyboardInterrupt):
        create_run(source, Settings(), run_id=run_id)
    directory = run_dir(run_id)
    assert status(directory)["status"] == "import_interrupted"
    assert status(directory)["messages"] == 0
    with pytest.raises(ValueError, match="already exists"):
        create_run(source, Settings(), run_id=run_id)
    with pytest.raises(ValueError, match="source import did not complete"):
        resume(directory, False)


def test_cancel_during_import_cannot_start_an_inference_worker(isolated, monkeypatch):
    source = isolated / "input.jsonl"
    source.write_text('{"text":"Sample record"}\n')
    run_id = "2" * 32

    def stop(_snapshot, _format):
        assert cancel(run_dir(run_id))["status"] == "importing"
        return iter(())

    monkeypatch.setattr("formal_english_audit.storage.iter_messages", stop)
    parser = build_parser()
    result = dispatch(parser.parse_args(["run", str(source), "--run-id", run_id]))
    assert result["run_id"] == run_id
    assert result["status"] == "import_cancelled"
    assert "spawned_pid" not in result


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("missing", "Missing, duplicated"),
        ("duplicate", "Missing, duplicated"),
        ("wrongoffset", "offsets"),
        ("unknown_rule", "Unknown rule"),
        ("bad_compliance", "compliance"),
        ("truncated", "Truncated model"),
        ("bad_citation", "reference passage that was not supplied"),
    ],
)
def test_structured_faults_cannot_be_reported_clean(
    isolated, settings, backend_server, fault, reason
):
    backend_server["response_fault"] = fault
    path = run_fixture(isolated, settings, "Hello")
    assert status(path)["status"] == "completed_with_failures"
    message = get_message(path, 1)
    assert reason in message["failure"]
    assert message["corrected"] == "Hello" and not message["findings"]


def test_review_persists_originals_and_rebuilds_only_after_acceptance(isolated, settings):
    source = "After walking home, the door was open."
    path = run_fixture(isolated, settings, source)
    f = get_errors(path)["items"][0]
    assert get_message(path, 1)["corrected"] == source
    review(path, f["id"], "accepted", "Context confirms the intended subject.")
    assert get_message(path, 1)["corrected"] == "After I walked home, the door was open."
    review(path, f["id"], "rejected", "Reconsidered after checking the original.")
    export(path)
    assert get_message(path, 1)["original"] == source
    assert get_message(path, 1)["corrected"] == source
    assert get_errors(path, review_status="rejected")["total"] == 1
    record = json.loads((path / "messages.jsonl").read_text())
    assert record["findings"][0]["review_status"] == "rejected"


def test_blocked_edits_cannot_be_approved(isolated, settings, backend_server):
    backend_server["conflict"] = True
    path = run_fixture(isolated, settings, "Hello")
    f = get_errors(path)["items"][0]
    with pytest.raises(ValueError, match="Blocked findings"):
        review(path, f["id"], "accepted", "This remains a conflict.")


def test_conflict_can_be_resolved_by_rejecting_alternative(isolated, settings, backend_server):
    backend_server["conflict"] = True
    path = run_fixture(isolated, settings, "Hello")
    findings = get_errors(path)["items"]
    correct = next(f for f in findings if f["replacement"] == ".")
    alternative = next(f for f in findings if f["replacement"] != ".")
    review(path, alternative["id"], "rejected", "Unjustified expansion.")
    review(path, correct["id"], "accepted", "A final full stop is appropriate.")
    assert get_message(path, 1)["corrected"] == "Hello."


def test_languagetool_utf16_offsets_and_protected_filtering(settings, backend_server):
    backend_server["lt_matches"] = [
        {
            "offset": 3,
            "length": 3,
            "message": "Typo",
            "replacements": [{"value": "the"}],
            "rule": {"id": "SPELL"},
        }
    ]

    async def scan():
        backend = Backends(settings, load_assets(settings))
        try:
            return await backend.scan({"original": "😀 teh.", "protected": []})
        finally:
            await backend.close()

    matches = asyncio.run(scan())
    assert matches[0]["start"] == 2 and matches[0]["end"] == 5 and matches[0]["text"] == "teh"


def test_config_precedence_and_local_network_boundary(isolated, monkeypatch):
    import yaml

    from formal_english_audit.config import config_path

    config_path().write_text(
        yaml.safe_dump({"model": "file", "endpoint": "http://localhost:8000/v1"})
    )
    monkeypatch.setenv("FORMAL_ENGLISH_AUDIT_MODEL", "environment")
    assert load_settings().model == "environment"
    assert load_settings({"model": "cli"}).model == "cli"
    with pytest.raises(ValueError):
        Settings(endpoint="https://third-party.example/v1")
    with pytest.raises(ValueError):
        Settings(endpoint="http://secret@example.com/v1", allow_remote=True)
    with pytest.raises(ValueError):
        Settings(extra_body={"messages": []})


def test_install_symlinks_preserve_existing_files(isolated):
    source = isolated / "source"
    source.write_text("original")
    destination = isolated / "bin/tool"
    symlink(source, destination)
    assert destination.is_symlink() and destination.resolve() == source
    symlink(source, destination)
    another = isolated / "another"
    another.write_text("existing work")
    with pytest.raises(ValueError):
        symlink(source, another)
    assert another.read_text() == "existing work"


def test_error_query_search_and_status_filters(isolated, settings):
    path = run_fixture(isolated, settings, "Hello")
    assert get_errors(path, q="Hello", status="complete")["total"] == 1
    assert get_errors(path, q="missing")["total"] == 0
    assert get_errors(path, status="pending")["total"] == 0
