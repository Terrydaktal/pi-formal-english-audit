"""CPU screening with explicit candidate provenance and bounded model selection."""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import re
import time

from .annotations import Finding, reconcile, touches_protected, validate_finding
from .backends import safe_failure
from .storage import connect, decode_message, dumps

LT_RULES = {
    "MORFOLOGIK_RULE_EN_GB": "ORTH.SPELLING",
    "UPPERCASE_SENTENCE_START": "ORTH.CAPITAL",
    "I_LOWERCASE": "ORTH.CAPITAL",
    "WHITESPACE_RULE": "ORTH.SPACE",
    "CONSECUTIVE_SPACES": "ORTH.SPACE",
    "SENTENCE_WHITESPACE": "ORTH.SPACE",
    "EN_A_VS_AN": "NP.ARTICLE",
    "ENGLISH_WORD_REPEAT_RULE": "LEX.REDUNDANCY",
    "COMMA_PARENTHESIS_WHITESPACE": "PUNCT.COMMA",
}
CONTRACTIONS = {
    "can't": "cannot",
    "won't": "will not",
    "don't": "do not",
    "doesn't": "does not",
    "didn't": "did not",
    "isn't": "is not",
    "aren't": "are not",
    "wasn't": "was not",
    "weren't": "were not",
    "haven't": "have not",
    "hasn't": "has not",
    "hadn't": "had not",
    "couldn't": "could not",
    "shouldn't": "should not",
    "wouldn't": "would not",
    "mustn't": "must not",
    "i'm": "I am",
    "i've": "I have",
    "we're": "we are",
    "you're": "you are",
    "they're": "they are",
}
CONTRACTION_PATTERN = re.compile(
    r"\b(?:"
    + "|".join(re.escape(k).replace("'", "['’]") for k in CONTRACTIONS if "'" in k)
    + r")\b",
    re.IGNORECASE,
)


def policy_candidates(message: dict, policy: dict) -> list[dict]:
    text, candidates = message["original"], []

    def add(start, end, replacement, rule_id, explanation):
        candidate = {
            "start": start,
            "end": end,
            "text": text[start:end],
            "replacements": [replacement],
            "explanation": explanation,
            "rule": {"id": rule_id, "issueType": "style"},
            "provenance": "local_policy",
        }
        if not touches_protected(candidate, message["protected"]):
            candidates.append(candidate)

    initial = re.match(r"\s*([a-z])", text)
    if initial:
        add(
            initial.start(1),
            initial.end(1),
            initial[1].upper(),
            "ORTH.CAPITAL",
            "The initial word may need a capital letter in formal prose; check names and context.",
        )
    for match in re.finditer(r"\bi\b", text):
        add(
            match.start(),
            match.end(),
            "I",
            "ORTH.CAPITAL",
            "The first-person pronoun I is capitalised; verify that this token is a pronoun.",
        )
    if policy["settings"]["contractions"] == "flag":
        for match in CONTRACTION_PATTERN.finditer(text):
            replacement = CONTRACTIONS[match[0].lower().replace("’", "'")]
            if match[0][0].isupper() and not replacement.startswith("I"):
                replacement = replacement[0].upper() + replacement[1:]
            add(
                match.start(),
                match.end(),
                replacement,
                "REG.CONTRACTION",
                "The selected formal-register policy flags contractions; confirm the intended expansion.",
            )
    if policy["settings"]["terminal_punctuation"] == "flag" and text.strip():
        end = len(text.rstrip())
        if text[end - 1] not in ".!?…:;\"'”’)]}":
            add(
                end,
                end,
                ".",
                "STYLE.TERMINAL",
                "The message may need terminal punctuation; headings, fragments and context require review.",
            )
    return candidates


def has_language(message: dict) -> bool:
    text = list(message["original"])
    for span in message["protected"]:
        text[span["start"] : span["end"]] = " " * (span["end"] - span["start"])
    return any(c.isalpha() for c in text)


def classify_candidates(message: dict, candidates: list[dict], bundle: dict) -> list[dict]:
    findings = []
    for candidate in candidates:
        if not candidate["replacements"]:
            continue
        checker = candidate.get("rule", {})
        rule_id = (
            checker.get("id")
            if candidate["provenance"] == "local_policy"
            else LT_RULES.get(checker.get("id"))
        )
        if not rule_id:
            issue = checker.get("issueType", "")
            rule_id = {
                "misspelling": "ORTH.SPELLING",
                "typographical": "ORTH.OTHER",
                "style": "STYLE.OTHER",
                "grammar": "SYN.OTHER",
            }.get(issue, "LEX.OTHER")
            if rule_id not in bundle["taxonomy"]["rules"]:
                rule_id = "LEX.OTHER"
        replacement = candidate["replacements"][0]
        if candidate["text"] == replacement:
            continue
        rule = bundle["taxonomy"]["rules"][rule_id]
        finding = validate_finding(
            message["original"],
            Finding(
                start=candidate["start"],
                end=candidate["end"],
                text=candidate["text"],
                replacement=replacement,
                rule_id=rule_id,
                compliance=rule["compliance"],
                explanation=candidate["explanation"],
                requires_review=True,
            ),
            bundle["taxonomy"]["rules"],
            bundle["policy"],
        )
        finding.update(
            provenance=[candidate["provenance"]],
            checker_rule=checker,
            candidate_status="unverified_checker_candidate",
            authority="checker_candidate",
        )
        findings.append(finding)
    return reconcile(findings, message["protected"])


async def screen_all(path, backend, stopped) -> bool:
    """Scan every record before choosing a reproducible, bounded model subset."""
    with connect(path) as db:
        if db.execute(
            "SELECT 1 FROM attempts WHERE phase='selection' AND outcome='completed'"
        ).fetchone():
            return True
    semaphore, cache = asyncio.Semaphore(8), {}

    async def one(message):
        async with semaphore:
            if not has_language(message):
                return (
                    message,
                    [],
                    [],
                    [],
                    {"basis": "no_unprotected_language", "priority": 0},
                    None,
                )
            cache_key = hashlib.sha256(
                dumps([message["original"], message["protected"]]).encode()
            ).digest()
            for attempt in range(backend.settings.retries + 1):
                try:
                    if cache_key not in cache:
                        cache[cache_key] = await backend.scan(message)
                        if len(cache) > 4096:
                            cache.pop(next(iter(cache)))
                    lt = cache[cache_key]
                    local = policy_candidates(message, backend.bundle["policy"])
                    findings = classify_candidates(message, lt + local, backend.bundle)
                    grammar = sum(c.get("rule", {}).get("issueType") == "grammar" for c in lt)
                    priority = (
                        grammar * 100 + len(lt) * 10 + min(len(message["original"]) // 100, 20)
                    )
                    meta = {
                        "basis": "local_checkers",
                        "priority": priority,
                        "languagetool_candidates": len(lt),
                        "policy_candidates": len(local),
                        "model_selected": False,
                        "model_review_completed": False,
                    }
                    return message, lt, local, findings, meta, None
                except Exception as exc:
                    if attempt == backend.settings.retries:
                        return (
                            message,
                            [],
                            [],
                            [],
                            {"basis": "checker_failed", "priority": 0},
                            safe_failure(exc),
                        )
                    await asyncio.sleep(min(2**attempt, 8))

    cursor = 0
    while not stopped.is_set():
        with connect(path) as db:
            if db.execute("SELECT cancel_requested FROM runs").fetchone()[0]:
                stopped.set()
                return False
            rows = db.execute(
                """SELECT m.* FROM messages m WHERE m.key>? AND NOT EXISTS
                (SELECT 1 FROM passes p WHERE p.message_key=m.key AND p.phase='screening')
                ORDER BY m.key LIMIT 256""",
                (cursor,),
            ).fetchall()
        if not rows:
            break
        records = await asyncio.gather(*(one(decode_message(r)) for r in rows))
        now = time.time()
        with connect(path) as db:
            for message, lt, local, findings, meta, failure in records:
                key = message["key"]
                for phase, result in (
                    ("languagetool", lt),
                    ("policy_candidates", local),
                    ("screening", meta),
                ):
                    db.execute(
                        "INSERT OR REPLACE INTO passes VALUES(?,?,?,?)",
                        (key, phase, dumps(result), now),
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
                    "UPDATE messages SET status=?,failure=? WHERE key=?",
                    ("failed" if failure else "complete", failure, key),
                )
            db.execute("UPDATE runs SET updated=?", (now,))
            db.commit()
        cursor = rows[-1]["key"]
    if stopped.is_set():
        return False
    with connect(path) as db:
        eligible = db.execute("""SELECT m.key FROM messages m JOIN passes p ON p.message_key=m.key
            AND p.phase='screening' WHERE m.status='complete' AND json_extract(p.result,'$.basis')='local_checkers'
            ORDER BY json_extract(p.result,'$.priority') DESC,m.key""").fetchall()
        keys = [r[0] for r in eligible]
        limit = min(len(keys), backend.settings.model_message_limit)
        ranked_count = (limit * 4) // 5
        chosen = keys[:ranked_count]
        chosen += random.Random(path.name).sample(sorted(keys[ranked_count:]), limit - ranked_count)
        for key in chosen:
            row = db.execute(
                "SELECT result FROM passes WHERE message_key=? AND phase='screening'", (key,)
            ).fetchone()
            meta = dict(json.loads(row[0]), model_selected=True)
            db.execute(
                "UPDATE passes SET result=? WHERE message_key=? AND phase='screening'",
                (dumps(meta), key),
            )
            db.execute("UPDATE messages SET status='pending' WHERE key=?", (key,))
        db.execute(
            "INSERT INTO attempts(message_keys,phase,attempt,outcome,detail,created) VALUES(?,?,?,?,?,?)",
            (
                "[]",
                "selection",
                0,
                "completed",
                dumps(
                    {
                        "selected": limit,
                        "eligible": len(keys),
                        "ranked": ranked_count,
                        "sampled": limit - ranked_count,
                        "method": "grammar_candidates_then_uniform_sample",
                        "model_time_budget_seconds": backend.settings.model_time_budget,
                    }
                ),
                time.time(),
            ),
        )
        db.commit()
    return True


def finish_budget(path):
    """Preserve checker candidates and explicitly label unfinished model reviews."""
    with connect(path) as db:
        rows = db.execute(
            "SELECT key FROM messages WHERE status IN ('pending','processing')"
        ).fetchall()
        for (key,) in rows:
            row = db.execute(
                "SELECT result FROM passes WHERE message_key=? AND phase='screening'", (key,)
            ).fetchone()
            if row:
                meta = dict(
                    json.loads(row[0]), model_review_completed=False, model_deferred="time_budget"
                )
                db.execute(
                    "UPDATE passes SET result=? WHERE message_key=? AND phase='screening'",
                    (dumps(meta), key),
                )
                db.execute("UPDATE messages SET status='complete' WHERE key=?", (key,))
        db.execute(
            "INSERT INTO attempts(message_keys,phase,attempt,outcome,detail,created) VALUES(?,?,?,?,?,?)",
            (
                "[]",
                "model_budget",
                0,
                "exhausted",
                dumps({"deferred_messages": len(rows)}),
                time.time(),
            ),
        )
        db.commit()
