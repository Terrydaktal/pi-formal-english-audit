from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .annotations import protected_spans
from .config import Settings, data_root, load_assets
from .ingest import iter_messages


def dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def run_dir(run_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", run_id):
        raise ValueError("Invalid run ID")
    path = data_root() / "runs" / run_id
    if not (path / "errors.sqlite").is_file():
        raise ValueError("Run does not exist")
    return path


@contextmanager
def connect(path: Path):
    db = sqlite3.connect(path / "errors.sqlite", timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA busy_timeout=30000")
    try:
        yield db
    finally:
        db.close()


SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE runs(id TEXT PRIMARY KEY,status TEXT,created REAL,updated REAL,
 settings TEXT,bundle TEXT,source TEXT,source_sha256 TEXT,cancel_requested INTEGER DEFAULT 0,
 worker_pid INTEGER,last_error TEXT,engine_versions TEXT DEFAULT '{}');
CREATE TABLE rules(id TEXT PRIMARY KEY,definition TEXT NOT NULL);
CREATE TABLE messages(key INTEGER PRIMARY KEY,message_id TEXT NOT NULL,conversation_id TEXT,
 speaker TEXT,timestamp TEXT,original TEXT NOT NULL,corrected TEXT,metadata TEXT,
 protected TEXT,word_count INTEGER,status TEXT DEFAULT 'pending',failure TEXT);
CREATE INDEX message_status ON messages(status,key);
CREATE INDEX message_speaker ON messages(speaker,key);
CREATE INDEX message_conversation ON messages(conversation_id,key);
CREATE INDEX message_timestamp ON messages(timestamp,key);
CREATE TABLE passes(message_key INTEGER REFERENCES messages(key),phase TEXT,result TEXT,
 created REAL,PRIMARY KEY(message_key,phase));
CREATE TABLE findings(id INTEGER PRIMARY KEY,message_key INTEGER REFERENCES messages(key),
 category TEXT,subtype TEXT,rule_id TEXT,compliance TEXT,review_status TEXT,detail TEXT);
CREATE INDEX finding_message ON findings(message_key,id);
CREATE INDEX finding_category ON findings(category,message_key);
CREATE INDEX finding_rule ON findings(rule_id,message_key);
CREATE INDEX finding_review ON findings(review_status,message_key);
CREATE INDEX finding_compliance ON findings(compliance,message_key);
CREATE TABLE attempts(id INTEGER PRIMARY KEY,message_keys TEXT,phase TEXT,attempt INTEGER,
 outcome TEXT,detail TEXT,created REAL);
CREATE TABLE review_decisions(id INTEGER PRIMARY KEY,finding_id INTEGER REFERENCES findings(id),
 decision TEXT,reason TEXT,created REAL);
PRAGMA user_version=1;
"""


class ImportCancelled(Exception):
    pass


def create_run(source: Path, settings: Settings, format_name: str = "auto", run_id: str | None = None) -> dict:
    source = source.expanduser().resolve(strict=True)
    bundle = load_assets(settings)
    root = data_root() / "runs"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    run_id = uuid.uuid4().hex if run_id is None else run_id
    if not re.fullmatch(r"[a-f0-9]{32}", run_id):
        raise ValueError("Invalid run ID")
    # Reuse the launcher's authenticated Radiance cache contract. Each audit has
    # its own identity; it never shares or replaces an interactive Pi chat cache.
    snapshot_abi = os.environ.get("QWEN_RADIANCE_CACHE_ABI")
    if (
        settings.mode in {"targeted", "screened"}
        and snapshot_abi
        and settings.model == "qwen3.8-27b-uncensored-mxfp4-public-snapshot-candidate"
    ):
        extra = dict(settings.extra_body)
        transfer = dict(extra.get("kv_transfer_params", {}))
        if "qwen_chat" not in transfer and "cache_salt" not in extra:
            identity = hashlib.sha256(f"formal-english-audit:{run_id}".encode()).hexdigest()
            generation = bundle["sha256"]
            transfer.update(
                qwen_chat={
                    "id": identity,
                    "generation": generation,
                    "title": "Formal English audit",
                    "cwd": str(source.parent),
                },
                qwen_snapshot_abi=snapshot_abi,
            )
            extra.update(
                cache_salt=f"qwen-chat-cache-v1:{identity}:{generation}",
                kv_transfer_params=transfer,
            )
            settings = Settings(**dict(settings.model_dump(), extra_body=extra))
    path = root / run_id
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        raise ValueError(f"Run {run_id} already exists; use status to inspect it") from None
    import fcntl

    with (path / "import.lock").open("xb") as lock, connect(path) as db:
        fcntl.flock(lock, fcntl.LOCK_EX)
        db.executescript(SCHEMA)
        now = time.time()
        db.execute(
            "INSERT INTO runs(id,status,created,updated,settings,bundle,source,source_sha256) VALUES(?,?,?,?,?,?,?,?)",
            (
                run_id,
                "importing",
                now,
                now,
                dumps(settings.model_dump()),
                dumps(bundle),
                str(source),
                "",
            ),
        )
        db.executemany(
            "INSERT INTO rules VALUES(?,?)",
            [(k, dumps(v)) for k, v in bundle["taxonomy"]["rules"].items()],
        )
        db.commit()
        snapshot = path / ("source" + source.suffix)
        partial = path / "source.partial"
        if partial == snapshot:
            partial = path / "source.partial.tmp"

        def check_cancelled():
            if db.execute("SELECT cancel_requested FROM runs").fetchone()[0]:
                raise ImportCancelled

        try:
            # Publish the immutable source only after the copy and digest finish.
            digest = hashlib.sha256()
            with source.open("rb") as original, partial.open("xb") as target:
                os.chmod(partial, 0o600)
                for chunk in iter(lambda: original.read(1024 * 1024), b""):
                    check_cancelled()
                    digest.update(chunk)
                    target.write(chunk)
            partial.replace(snapshot)
            db.execute("UPDATE runs SET source_sha256=?", (digest.hexdigest(),))
            db.commit()
            for key, message in enumerate(iter_messages(snapshot, format_name), 1):
                protected = protected_spans(message["original"], message["explicit_protected"])
                if not bundle["policy"]["settings"].get("protect_quotations", True):
                    protected = [s for s in protected if s["kind"] != "quote"]
                db.execute(
                    """INSERT INTO messages(key,message_id,conversation_id,speaker,timestamp,original,
                  corrected,metadata,protected,word_count) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        key,
                        message["message_id"],
                        message["conversation_id"],
                        message["speaker"],
                        None if message["timestamp"] is None else str(message["timestamp"]),
                        message["original"],
                        message["original"],
                        dumps(message["metadata"]),
                        dumps(protected),
                        len(re.findall(r"\b\w+(?:['’-]\w+)*\b", message["original"])),
                    ),
                )
                if key % 1000 == 0:
                    db.commit()
                    check_cancelled()
            db.execute("UPDATE runs SET status=CASE WHEN cancel_requested THEN 'import_cancelled' ELSE 'queued' END,updated=?",
                       (time.time(),))
            db.commit()
        except ImportCancelled:
            db.rollback()
            partial.unlink(missing_ok=True)
            db.execute("UPDATE runs SET status='import_cancelled',updated=?", (time.time(),))
            db.commit()
        except Exception as exc:
            db.rollback()
            partial.unlink(missing_ok=True)
            db.execute(
                "UPDATE runs SET status='import_failed',last_error=?,updated=?",
                (
                    f"Import failed: {type(exc).__name__}; check the export adapter and record structure",
                    time.time(),
                ),
            )
            db.commit()
            raise ValueError(
                f"Import failed for run {run_id}: {type(exc).__name__}; source snapshot retained"
            ) from None
    return status(path)


def run_info(path: Path) -> dict:
    with connect(path) as db:
        row = dict(db.execute("SELECT * FROM runs").fetchone())
    for field in ("settings", "bundle", "engine_versions"):
        row[field] = json.loads(row[field])
    return row


def status(path: Path) -> dict:
    info = run_info(path)
    with connect(path) as db:
        counts = {
            row[0]: row[1]
            for row in db.execute("SELECT status,count(*) FROM messages GROUP BY status")
        }
        findings = db.execute("SELECT count(*) FROM findings").fetchone()[0]
        reviewed = db.execute(
            "SELECT count(*) FROM findings WHERE review_status='needs_review'"
        ).fetchone()[0]
        completed_passes = dict(db.execute("SELECT phase,count(*) FROM passes GROUP BY phase"))
    state = info["status"]
    if state == "importing" and (path / "import.lock").is_file():
        import fcntl

        with (path / "import.lock").open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                state = run_info(path)["status"]
                if state == "importing":
                    state = "import_interrupted"
            except BlockingIOError:
                pass
    if state == "running" and info["worker_pid"]:
        # PID existence alone is insufficient; verify the per-run flock is held.
        import fcntl

        with (path / "worker.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                state = "interrupted"
            except BlockingIOError:
                pass
    result = {
        "run_id": info["id"],
        "status": state,
        "messages": sum(counts.values()),
        "counts": counts,
        "findings": findings,
        "needs_review": reviewed,
        "completed_passes": completed_passes,
        "last_error": info["last_error"],
        "directory": str(path),
        "mode": info["settings"]["mode"],
        "endpoint": info["settings"]["endpoint"],
        "model": info["settings"]["model"],
        "report": str(path / "report.html"),
    }
    if info["settings"]["mode"] == "screened":
        with connect(path) as db:
            scanned, selected, model_reviewed, deferred = db.execute("""SELECT count(*),
                coalesce(sum(json_extract(result,'$.model_selected')=1),0),
                coalesce(sum(json_extract(result,'$.model_review_completed')=1),0),
                coalesce(sum(json_extract(result,'$.model_deferred')='time_budget'),0)
                FROM passes WHERE phase='screening'""").fetchone()
        result["screening"] = {
            "checker_scanned": scanned,
            "selected_for_qwen": selected,
            "qwen_review_completed": model_reviewed,
            "checker_only": scanned - model_reviewed,
            "model_deferred_by_budget": deferred,
            "model_message_limit": info["settings"]["model_message_limit"],
            "model_time_budget_seconds": info["settings"]["model_time_budget"],
            "candidate_policy": "Unverified checker suggestions require review; screening does not establish absence of errors",
        }
    return result


def decode_message(row) -> dict:
    data = dict(row)
    for field in ["metadata", "protected"]:
        data[field] = json.loads(data[field])
    return data


def get_message(path: Path, key: int) -> dict:
    with connect(path) as db:
        row = db.execute("SELECT * FROM messages WHERE key=?", (key,)).fetchone()
        if row is None:
            raise ValueError("Message key does not exist")
        message = decode_message(row)
        message["findings"] = [
            dict(json.loads(r["detail"]), id=r["id"], review_status=r["review_status"])
            for r in db.execute("SELECT * FROM findings WHERE message_key=? ORDER BY id", (key,))
        ]
        message["passes"] = {
            r["phase"]: json.loads(r["result"])
            for r in db.execute("SELECT * FROM passes WHERE message_key=?", (key,))
        }
    return message


def get_message_text(path: Path, key: int, field: str, offset: int, limit: int) -> dict:
    """Return a bounded Unicode page without selecting audit passes or findings."""
    if field not in {"original", "corrected"}:
        raise ValueError("Message text field must be original or corrected")
    if offset < 0 or not 1 <= limit <= 4096:
        raise ValueError("Text offset must be nonnegative and text limit must be between 1 and 4096")
    with connect(path) as db:
        row = db.execute(
            f"SELECT key, message_id, status, {field} AS text FROM messages WHERE key=?", (key,)
        ).fetchone()
    if row is None:
        raise ValueError("Message key does not exist")
    text = row["text"]
    count = len(text) if text is not None else 0
    if offset > count:
        raise ValueError("Text offset is beyond the end of the message")
    return {
        "key": row["key"],
        "message_id": row["message_id"][:256],
        "status": row["status"],
        "field": field,
        "text": text[offset:offset + limit] if text is not None else None,
        "text_length": count,
        "text_offset": offset,
        "next_text_offset": offset + limit if offset + limit < count else None,
    }


def filter_sql(filters: dict, prefix: str = "") -> tuple[str, list]:
    clauses, values = [], []
    for field in ["speaker", "conversation_id", "status"]:
        if filters.get(field):
            clauses.append(f"m.{field}=?")
            values.append(filters[field])
    for field, op in [("date_from", ">="), ("date_to", "<=")]:
        if filters.get(field):
            clauses.append(f"m.timestamp {op} ?")
            values.append(filters[field])
    if filters.get("q"):
        clauses.append("m.original LIKE ? ESCAPE '\\'")
        values.append(
            "%" + filters["q"].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        )
    error_clauses, error_values = [], []
    for field in ["category", "subtype", "rule_id", "compliance", "review_status"]:
        if filters.get(field):
            error_clauses.append(f"f.{field}=?")
            error_values.append(filters[field])
    if error_clauses or filters.get("has_findings"):
        clauses.append(
            "EXISTS(SELECT 1 FROM findings f WHERE f.message_key=m.key"
            + (" AND " + " AND ".join(error_clauses) if error_clauses else "")
            + ")"
        )
        values.extend(error_values)
    return (prefix + " AND ".join(clauses) if clauses else ""), values


def list_messages(path: Path, limit: int = 25, offset: int = 0, **filters) -> dict:
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    where, values = filter_sql(filters, " WHERE ")
    with connect(path) as db:
        total = db.execute("SELECT count(*) FROM messages m" + where, values).fetchone()[0]
        rows = db.execute(
            "SELECT m.* FROM messages m" + where + " ORDER BY m.key LIMIT ? OFFSET ?",
            values + [limit, offset],
        ).fetchall()
        items = [decode_message(row) for row in rows]
        for item in items:
            item["findings"] = [
                dict(json.loads(r["detail"]), id=r["id"], review_status=r["review_status"])
                for r in db.execute(
                    "SELECT * FROM findings WHERE message_key=? ORDER BY id", (item["key"],)
                )
            ]
    return {"items": items, "total": total, "limit": limit, "offset": offset}


def get_errors(path: Path, limit: int = 25, offset: int = 0, **filters) -> dict:
    clauses, values = [], []
    for field in ["category", "subtype", "rule_id", "compliance", "review_status"]:
        if filters.get(field):
            clauses.append(f"f.{field}=?")
            values.append(filters[field])
    message_filters = {
        k: v
        for k, v in filters.items()
        if k in {"speaker", "conversation_id", "q", "status", "date_from", "date_to"}
    }
    message_where, message_values = filter_sql(message_filters)
    if message_where:
        clauses.append(message_where)
        values.extend(message_values)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    query = " FROM findings f JOIN messages m ON m.key=f.message_key" + where
    with connect(path) as db:
        total = db.execute("SELECT count(*)" + query, values).fetchone()[0]
        rows = db.execute(
            "SELECT f.*,m.message_id,m.speaker" + query + " ORDER BY f.id LIMIT ? OFFSET ?",
            values + [max(1, min(limit, 100)), max(0, offset)],
        ).fetchall()
    return {
        "total": total,
        "items": [
            dict(
                json.loads(r["detail"]),
                id=r["id"],
                message_key=r["message_key"],
                message_id=r["message_id"],
                speaker=r["speaker"],
                review_status=r["review_status"],
            )
            for r in rows
        ],
    }


def summary(path: Path) -> dict:
    result = status(path)
    with connect(path) as db:
        words = db.execute("SELECT coalesce(sum(word_count),0) FROM messages").fetchone()[0]
        affected = db.execute(
            "SELECT count(DISTINCT message_key) FROM findings WHERE review_status!='rejected'"
        ).fetchone()[0]
        groups = [
            dict(row)
            for row in db.execute("""SELECT category,compliance,count(*) AS findings,
          count(DISTINCT message_key) AS affected_messages FROM findings WHERE review_status!='rejected'
          GROUP BY category,compliance ORDER BY findings DESC""")
        ]
        for group in groups:
            group["per_1000_words"] = round(1000 * group["findings"] / words, 3) if words else 0
    result.update(
        words=words,
        affected_messages=affected,
        distribution=groups,
        completeness="Detection coverage is not guaranteed; unreviewed findings may include false positives.",
    )
    return result
