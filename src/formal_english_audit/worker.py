from __future__ import annotations

import asyncio
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from .annotations import apply_edits, reconcile
from .backends import Backends, safe_failure
from .config import Settings, data_root
from .storage import connect, decode_message, dumps, run_info, status


def update_run(path: Path, **fields):
    fields["updated"] = time.time()
    with connect(path) as db:
        db.execute("UPDATE runs SET " + ",".join(f"{k}=?" for k in fields), list(fields.values()))
        db.commit()


def spawn_worker(path: Path) -> dict:
    state = status(path)
    if state["status"] == "running" or state["status"].startswith("import"):
        raise ValueError("Run is active or the source import did not complete")
    with connect(path) as db:
        db.execute(
            "UPDATE runs SET cancel_requested=0,last_error=NULL,status='queued',updated=?",
            (time.time(),),
        )
        db.commit()
    process = subprocess.Popen(
        [sys.executable, "-m", "formal_english_audit", "_worker", path.name],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    result = status(path)
    result["spawned_pid"] = process.pid
    return result


def cancel(path: Path) -> dict:
    with connect(path) as db:
        state = db.execute("SELECT status FROM runs").fetchone()[0]
        if state == "importing":
            db.execute("UPDATE runs SET cancel_requested=1,updated=?", (time.time(),))
        elif state != "completed" and not state.startswith("import"):
            db.execute("UPDATE runs SET cancel_requested=1,updated=?", (time.time(),))
            if state != "running":
                db.execute("UPDATE runs SET status='cancelled'")
        db.commit()
    return status(path)


def resume(
    path: Path,
    retry_failed: bool = False,
    message_keys: list[int] | None = None,
    endpoint: str | None = None,
    model: str | None = None,
) -> dict:
    state = status(path)["status"]
    if state == "running" or state.startswith("import"):
        raise ValueError("Run is active or the source import did not complete")
    info = run_info(path)
    if model is not None and model != info["settings"]["model"]:
        raise ValueError("Resuming with a different model requires a new audit")
    settings = Settings(**dict(info["settings"], endpoint=endpoint or info["settings"]["endpoint"]))
    with connect(path) as db:
        if message_keys:
            for key in message_keys:
                row = db.execute("SELECT status FROM messages WHERE key=?", (key,)).fetchone()
                if row is None or row[0] != "failed":
                    raise ValueError("Targeted retry keys must refer to failed messages")
            db.executemany(
                "UPDATE messages SET status='pending',failure=NULL WHERE key=?",
                [(k,) for k in message_keys],
            )
        elif retry_failed:
            db.execute("UPDATE messages SET status='pending',failure=NULL WHERE status='failed'")
        db.execute("UPDATE messages SET status='pending' WHERE status='processing'")
        if settings.endpoint != info["settings"]["endpoint"]:
            db.execute(
                "INSERT INTO attempts(message_keys,phase,attempt,outcome,detail,created) VALUES(?,?,?,?,?,?)",
                (
                    "[]",
                    "transport",
                    0,
                    "changed",
                    dumps(
                        {
                            "from_endpoint": info["settings"]["endpoint"],
                            "to_endpoint": settings.endpoint,
                            "model": settings.model,
                        }
                    ),
                    time.time(),
                ),
            )
            db.execute("UPDATE runs SET settings=?", (dumps(settings.model_dump()),))
        db.commit()
    return spawn_worker(path)


def checkpoint(path, key, phase, result):
    with connect(path) as db:
        db.execute(
            "INSERT OR REPLACE INTO passes VALUES(?,?,?,?)",
            (key, phase, dumps(result), time.time()),
        )
        db.commit()


def needs_verification(target: dict, findings: list[dict]) -> bool:
    reconciled = reconcile(findings, target["protected_spans"])
    if any(f["requires_review"] or f.get("blocked_reason") for f in reconciled):
        return True
    # Recheck independent checker candidates that the first model pass rejected.
    # A match need only overlap a retained finding: detectors may choose different
    # boundaries for the same construction.
    return any(
        not any(
            (f["start"] <= candidate["start"] <= f["end"])
            or (candidate["start"] <= f["start"] < candidate["end"])
            for f in findings
            if not f.get("suppressed_by_policy")
        )
        for candidate in target["languagetool_candidates"] + target.get("policy_candidates", [])
    )


def context_for(path: Path, key: int, conversation: str) -> list[dict]:
    with connect(path) as db:
        before = db.execute(
            "SELECT key,speaker,original FROM messages WHERE conversation_id=? AND key<? ORDER BY key DESC LIMIT 1",
            (conversation, key),
        ).fetchone()
        after = db.execute(
            "SELECT key,speaker,original FROM messages WHERE conversation_id=? AND key>? ORDER BY key LIMIT 1",
            (conversation, key),
        ).fetchone()
    return [dict(r) for r in [before, after] if r is not None]


async def process_batch(path: Path, backend: Backends, messages: list[dict]):
    from .source_library import materialize, search

    settings = backend.settings
    keys = [m["key"] for m in messages]

    def record(phase, attempt, outcome, detail):
        with connect(path) as db:
            db.execute(
                "INSERT INTO attempts(message_keys,phase,attempt,outcome,detail,created) VALUES(?,?,?,?,?,?)",
                (dumps(keys), phase, attempt, outcome, detail, time.time()),
            )
            db.commit()

    try:
        histories = {}
        targets = []
        for message in messages:
            key = message["key"]
            with connect(path) as db:
                history = {
                    r[0]: json.loads(r[1])
                    for r in db.execute(
                        "SELECT phase,result FROM passes WHERE message_key=?", (key,)
                    )
                }
            histories[str(key)] = history
            if settings.mode in {"targeted", "screened"} and not message["original"].strip():
                if "eligibility" not in history:
                    history["eligibility"] = {"method": "deterministic", "reason": "empty_text"}
                    checkpoint(path, key, "eligibility", history["eligibility"])
                continue
            context = context_for(path, key, message["conversation_id"])
            if (
                len(message["original"]) + sum(len(c["original"]) for c in context)
                > settings.max_input_chars
            ):
                raise RuntimeError(
                    "Message plus neighbouring context exceeds max_input_chars; increase the configured budget and retry. Nothing was truncated"
                )
            if "languagetool" not in history:
                for attempt in range(settings.retries + 1):
                    try:
                        history["languagetool"] = await backend.scan(message)
                        record("languagetool", attempt + 1, "success", None)
                        checkpoint(path, key, "languagetool", history["languagetool"])
                        break
                    except Exception as exc:
                        record("languagetool", attempt + 1, "failed", safe_failure(exc))
                        if attempt == settings.retries:
                            raise RuntimeError(safe_failure(exc)) from None
                        await asyncio.sleep(min(2**attempt, 8))
            if "references" not in history:
                query = (
                    message["original"]
                    + " "
                    + " ".join(c.get("explanation", "") for c in history["languagetool"])
                )
                retrieved = search(query, snapshot=backend.bundle.get("library_snapshot", []))
                history["references"] = [
                    {k: v for k, v in passage.items() if k != "text"} for passage in retrieved
                ]
                checkpoint(path, key, "references", history["references"])
            targets.append(
                {
                    "message_id": str(key),
                    "original": message["original"],
                    "speaker": message["speaker"],
                    "context": context,
                    "protected_spans": message["protected"],
                    "languagetool_candidates": history["languagetool"],
                    "policy_candidates": history.get("policy_candidates", []),
                    "reference_excerpts": materialize(history["references"]),
                }
            )
        phases = (
            ["detection"]
            if settings.mode == "standard"
            else ["detection", "verification"]
            if settings.mode in {"targeted", "screened"}
            else ["detection", "coverage", "verification"]
        )
        for phase in phases:
            missing = [
                t
                for t in targets
                if phase not in histories[t["message_id"]]
                and "failure" not in histories[t["message_id"]]
            ]
            if settings.mode in {"targeted", "screened"} and phase == "verification":
                missing = [
                    t
                    for t in missing
                    if needs_verification(t, histories[t["message_id"]]["detection"])
                ]
            if not missing:
                continue
            proposals = {}
            if phase == "verification":
                for target in missing:
                    key = target["message_id"]
                    initial = histories[key]["detection"] + histories[key].get("coverage", [])
                    protected = next(m["protected"] for m in messages if str(m["key"]) == key)
                    proposed = reconcile(initial, protected)
                    proposals[key] = {
                        "findings": proposed,
                        "corrected": apply_edits(target["original"], proposed),
                    }

            def received(key, findings):
                histories[key][phase] = findings
                checkpoint(path, int(key), phase, findings)

            def failed(key, reason):
                histories[key]["failure"] = reason
                with connect(path) as db:
                    db.execute(
                        "UPDATE messages SET status='failed',failure=? WHERE key=?",
                        (reason, int(key)),
                    )
                    db.commit()

            await backend.analyse(missing, phase, proposals, record, received, failed)
        for message in messages:
            key = message["key"]
            history = histories[str(key)]
            if "failure" in history:
                continue
            final = history.get("verification", history.get("detection", []))
            # Preserve detector provenance for findings retained by verification.
            for f in final:
                for prior in history.get("detection", []) + history.get("coverage", []):
                    if (f["start"], f["end"], f["replacement"]) == (
                        prior["start"],
                        prior["end"],
                        prior["replacement"],
                    ):
                        f["provenance"] = sorted(set(f["provenance"] + prior["provenance"]))
            findings = reconcile(final, message["protected"])
            corrected = apply_edits(message["original"], findings)
            if "errant" not in history:
                alignment = (
                    await asyncio.to_thread(backend.align, message["original"], corrected)
                    if message["original"] != corrected
                    else []
                )
                checkpoint(path, key, "errant", alignment)
            with connect(path) as db:
                if settings.mode == "screened":
                    meta = dict(history["screening"], model_review_completed=True)
                    db.execute(
                        "UPDATE passes SET result=? WHERE message_key=? AND phase='screening'",
                        (dumps(meta), key),
                    )
                db.execute("DELETE FROM findings WHERE message_key=?", (key,))
                for f in findings:
                    db.execute(
                        "INSERT INTO findings(message_key,category,subtype,rule_id,compliance,review_status,detail) VALUES(?,?,?,?,?,?,?)",
                        (
                            key,
                            f["category"],
                            f["subtype"],
                            f["rule_id"],
                            f["compliance"],
                            f["review_status"],
                            dumps(f),
                        ),
                    )
                db.execute(
                    "UPDATE messages SET corrected=?,status='complete',failure=NULL WHERE key=?",
                    (corrected, key),
                )
                db.commit()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        failure = str(exc) if isinstance(exc, RuntimeError) else safe_failure(exc)
        with connect(path) as db:
            db.executemany(
                "UPDATE messages SET status='failed',failure=? WHERE key=? AND status!='complete'",
                [(failure, k) for k in keys],
            )
            db.commit()


async def work(path: Path):
    info = run_info(path)
    settings = Settings(**info["settings"])
    backend = Backends(settings, info["bundle"])
    with ExitStack() as stack:
        run_lock = stack.enter_context((path / "worker.lock").open("a"))
        try:
            fcntl.flock(run_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            await backend.close()
            return
        lock_root = data_root() / "locks"
        lock_root.mkdir(exist_ok=True, parents=True, mode=0o700)
        # Different loopback SSH ports may forward to the same GPU service.
        inference_lock = stack.enter_context((lock_root / "inference.lock").open("a"))
        try:
            fcntl.flock(inference_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            update_run(
                path,
                status="failed",
                last_error="Another audit is using inference; resume when it finishes",
            )
            await backend.close()
            return
        update_run(path, status="running", worker_pid=os.getpid(), last_error=None)
        tasks = set()
        stopped = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in [signal.SIGTERM, signal.SIGINT]:
            loop.add_signal_handler(sig, stopped.set)
        try:
            with connect(path) as db:
                if db.execute("SELECT cancel_requested FROM runs").fetchone()[0]:
                    stopped.set()
            if not stopped.is_set():
                preflight = asyncio.create_task(backend.preflight())
                while not preflight.done() and not stopped.is_set():
                    await asyncio.wait([preflight], timeout=0.3)
                    with connect(path) as db:
                        if db.execute("SELECT cancel_requested FROM runs").fetchone()[0]:
                            stopped.set()
                if stopped.is_set():
                    preflight.cancel()
                    await asyncio.gather(preflight, return_exceptions=True)
                else:
                    update_run(path, engine_versions=dumps(preflight.result()))
                with connect(path) as db:
                    db.execute("UPDATE messages SET status='pending' WHERE status='processing'")
                    db.commit()
            model_deadline = None
            if settings.mode == "screened" and not stopped.is_set():
                from .screening import screen_all

                await screen_all(path, backend, stopped)
                if not stopped.is_set():
                    with connect(path) as db:
                        row = db.execute(
                            "SELECT created FROM attempts WHERE phase='model_budget' AND outcome='started' ORDER BY id LIMIT 1"
                        ).fetchone()
                        started = row[0] if row else time.time()
                        if row is None:
                            db.execute(
                                "INSERT INTO attempts(message_keys,phase,attempt,outcome,detail,created) VALUES(?,?,?,?,?,?)",
                                ("[]", "model_budget", 0, "started", "{}", started),
                            )
                            db.commit()
                        model_deadline = started + settings.model_time_budget
            while not stopped.is_set():
                if model_deadline is not None and time.time() >= model_deadline:
                    from .screening import finish_budget

                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    tasks.clear()
                    finish_budget(path)
                    break
                with connect(path) as db:
                    if db.execute("SELECT cancel_requested FROM runs").fetchone()[0]:
                        stopped.set()
                        break
                    while len(tasks) < settings.concurrency:
                        rows = db.execute(
                            "SELECT * FROM messages WHERE status='pending' ORDER BY key LIMIT ?",
                            (settings.batch_size,),
                        ).fetchall()
                        if not rows:
                            break
                        messages = [decode_message(r) for r in rows]
                        db.executemany(
                            "UPDATE messages SET status='processing' WHERE key=?",
                            [(m["key"],) for m in messages],
                        )
                        db.commit()
                        tasks.add(asyncio.create_task(process_batch(path, backend, messages)))
                if not tasks:
                    break
                done, tasks = await asyncio.wait(
                    tasks, timeout=0.3, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    task.result()
                update_run(path)
            if stopped.is_set():
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                with connect(path) as db:
                    db.execute("UPDATE messages SET status='pending' WHERE status='processing'")
                    db.commit()
                update_run(path, status="cancelled")
            else:
                with connect(path) as db:
                    failed = db.execute(
                        "SELECT count(*) FROM messages WHERE status='failed'"
                    ).fetchone()[0]
                update_run(path, status="completed_with_failures" if failed else "completed")
            from .reports import export

            export(path)
        except Exception as exc:
            update_run(path, status="failed", last_error=safe_failure(exc))
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await backend.close()
            update_run(path, worker_pid=None)
