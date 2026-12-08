import json

import pytest

from formal_english_audit.ingest import iter_messages
from formal_english_audit.storage import create_run, get_message, run_dir


@pytest.mark.parametrize(
    "suffix,content,expected",
    [
        ("jsonl", '{"id":"x","speaker":"user","text":"Hello"}\n', ["Hello"]),
        ("json", '[{"text":"😀"},{"content":""}]', ["😀", ""]),
        ("json", '{"messages":[{"text":"Hello"}]}', ["Hello"]),
        ("csv", 'id,speaker,text\nx,user,"Hello, world"\n', ["Hello, world"]),
        ("txt", "one\n\nthree\n", ["one", "", "three"]),
    ],
)
def test_streaming_formats(isolated, suffix, content, expected):
    path = isolated / ("input." + suffix)
    path.write_text(content)
    assert [m["original"] for m in iter_messages(path)] == expected


def test_chatgpt_all_branches_and_non_text(isolated):
    payload = [
        {
            "id": "conversation",
            "mapping": {
                "root": {"message": None},
                "b": {
                    "parent": "a",
                    "message": {
                        "id": "two",
                        "author": {"role": "assistant"},
                        "create_time": 2,
                        "content": {"parts": [{"image": "asset"}]},
                    },
                },
                "a": {
                    "parent": "root",
                    "message": {
                        "id": "one",
                        "author": {"role": "user"},
                        "create_time": 1,
                        "content": {"parts": ["Hello"]},
                    },
                },
            },
        }
    ]
    path = isolated / "conversations.json"
    path.write_text(json.dumps(payload))
    result = list(iter_messages(path))
    assert [m["message_id"] for m in result] == ["one", "two"]
    assert result[1]["metadata"]["non_text_content"] == [{"image": "asset"}]


def test_snapshot_immutable_and_duplicate_source_ids_preserved(isolated, settings):
    path = isolated / "input.json"
    path.write_text('[{"id":"same","text":"A"},{"id":"same","text":"B"}]')
    run = create_run(path, settings)
    path.write_text("changed")
    directory = run_dir(run["run_id"])
    assert get_message(directory, 1)["original"] == "A"
    assert get_message(directory, 2)["message_id"] == "same"
    assert json.loads((directory / "source.json").read_text())[1]["text"] == "B"


def test_invalid_record_not_silently_skipped(isolated, settings):
    path = isolated / "input.jsonl"
    path.write_text('{"text":"first"}\n\n{"text":"last"}\n')
    with pytest.raises(ValueError, match="Import failed for run"):
        create_run(path, settings)


@pytest.mark.parametrize("payload", ['{"messages":{}}', '{"messages":"not an array"}', "[42]"])
def test_invalid_json_container_cannot_be_treated_as_empty(isolated, payload):
    path = isolated / "invalid.json"
    path.write_text(payload)
    with pytest.raises(ValueError):
        list(iter_messages(path))


def test_json_utf8_bom_and_multiline_csv_preserve_text(isolated):
    path = isolated / "bom.json"
    path.write_bytes(b'\xef\xbb\xbf[{"text":"hello"}]')
    assert list(iter_messages(path))[0]["original"] == "hello"
    path = isolated / "multiline.csv"
    path.write_text('id,text\n1,"First line\nSecond line"\n')
    assert list(iter_messages(path))[0]["original"] == "First line\nSecond line"
