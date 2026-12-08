from __future__ import annotations

import csv
import json
from pathlib import Path

import ijson


def json_stream(stream):
    stream.seek(0)
    raw = stream.buffer
    if raw.peek(3).startswith(b"\xef\xbb\xbf"):
        raw.read(3)
    return raw


def normalise(record: dict, position: int, conversation: str = "") -> dict:
    if not isinstance(record, dict):
        raise ValueError(f"Message {position}: expected an object")
    text = record.get("text", record.get("content"))
    if not isinstance(text, str):
        raise ValueError(
            f"Message {position}: text/content must be a string; use a format adapter for structured content"
        )
    known = {
        "id",
        "message_id",
        "text",
        "content",
        "speaker",
        "role",
        "timestamp",
        "date",
        "conversation_id",
        "protected_spans",
    }
    protected = record.get("protected_spans", [])
    if isinstance(protected, str):
        protected = json.loads(protected or "[]")
    return {
        "message_id": str(record.get("message_id", record.get("id", position))),
        "conversation_id": str(record.get("conversation_id", conversation)),
        "speaker": str(record.get("speaker", record.get("role", "unknown"))),
        "timestamp": record.get("timestamp", record.get("date")),
        "original": text,
        "metadata": {k: v for k, v in record.items() if k not in known},
        "explicit_protected": protected,
    }


def chatgpt_messages(conversation: dict):
    mapping = conversation.get("mapping")
    if not isinstance(mapping, dict):
        raise ValueError("ChatGPT conversation must contain mapping")
    nodes = [(key, node) for key, node in mapping.items() if node.get("message") is not None]
    nodes.sort(key=lambda item: (item[1]["message"].get("create_time") or 0, item[0]))
    for node_id, node in nodes:
        message = node["message"]
        content = message.get("content", {})
        parts = content.get("parts", [])
        # Non-text payloads are preserved in metadata and represented explicitly.
        # Text parts remain intact; no image/audio content is mislabelled audited prose.
        non_text = [p for p in parts if not isinstance(p, str)]
        text = "\n".join(p for p in parts if isinstance(p, str))
        if not parts and isinstance(content.get("text"), str):
            text = content["text"]
        yield {
            "id": message.get("id", node_id),
            "conversation_id": conversation.get("id", conversation.get("conversation_id", "")),
            "text": text,
            "speaker": message.get("author", {}).get("role", "unknown"),
            "timestamp": message.get("create_time"),
            "parent_id": node.get("parent"),
            "node_id": node_id,
            "non_text_content": non_text or (content if not text else None),
            "branch_policy": "all_message_nodes_in_timestamp_order",
            "message_metadata": message.get("metadata", {}),
        }


def iter_messages(path: Path, format_name: str = "auto"):
    if format_name == "auto":
        format_name = {
            ".jsonl": "jsonl",
            ".ndjson": "jsonl",
            ".json": "json",
            ".csv": "csv",
            ".txt": "text",
        }.get(path.suffix.lower(), "")
    position = 0
    with path.open("r", encoding="utf-8-sig", newline="") as stream:
        if format_name == "jsonl":
            for line_number, line in enumerate(stream, 1):
                if not line.strip():
                    raise ValueError(
                        f"Blank JSONL record at line {line_number}; no records were skipped"
                    )
                position += 1
                yield normalise(json.loads(line), position)
        elif format_name == "csv":
            reader = csv.DictReader(stream)
            if not reader.fieldnames or not {"text", "content"} & set(reader.fieldnames):
                raise ValueError("CSV requires a text or content header")
            for position, record in enumerate(reader, 1):
                if None in record or any(v is None for v in record.values()):
                    raise ValueError(f"Malformed CSV record {position}")
                yield normalise(record, position)
        elif format_name == "text":
            # A line is a message, including empty lines. Only the line terminator is removed.
            for position, line in enumerate(stream, 1):
                yield normalise({"text": line.removesuffix("\n").removesuffix("\r")}, position)
        elif format_name in {"json", "chatgpt"}:
            first = next((c for c in iter(lambda: stream.read(1), "") if not c.isspace()), "")
            stream.seek(0)
            if first == "[":
                prefix = "item"
            elif first == "{":
                keys = set()
                events = ijson.parse(json_stream(stream))
                for prefix_event, event, value in events:
                    if prefix_event == "" and event == "map_key":
                        keys.add(value)
                        if value in {"messages", "mapping"}:
                            _, container_event, _ = next(events)
                            expected = "start_array" if value == "messages" else "start_map"
                            if container_event != expected:
                                raise ValueError(
                                    "JSON messages must be an array and mapping must be an object"
                                )
                            break
                stream.seek(0)
                if "messages" in keys:
                    prefix = "messages.item"
                elif "mapping" in keys:
                    prefix = ""
                    format_name = "chatgpt"
                else:
                    raise ValueError("JSON object requires messages array or ChatGPT mapping")
            else:
                raise ValueError("Expected a JSON array or object")
            for record in ijson.items(json_stream(stream), prefix, use_float=True):
                if not isinstance(record, dict):
                    raise ValueError("JSON message/conversation entries must be objects")
                records = (
                    chatgpt_messages(record)
                    if format_name == "chatgpt" or "mapping" in record
                    else [record]
                )
                for item in records:
                    position += 1
                    yield normalise(item, position)
        else:
            raise ValueError("Supported formats: json, jsonl, csv, text, chatgpt")
