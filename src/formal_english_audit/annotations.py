from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

Compliance = Literal["standard_english_error", "formal_register", "house_style"]


class SourceCitation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: str
    passage_id: StrictInt = Field(ge=1)


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: StrictInt = Field(ge=0)
    end: StrictInt = Field(ge=0)
    text: str
    replacement: str
    rule_id: str
    compliance: Compliance
    explanation: str = Field(min_length=1)
    requires_review: bool
    secondary_tags: list[str] = Field(default_factory=list)
    source_citations: list[SourceCitation] = Field(default_factory=list)


class Analysis(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message_id: str
    findings: list[Finding]


class BatchResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    messages: list[Analysis]


def protected_spans(text: str, explicit: list | None = None) -> list[dict]:
    patterns = {
        "code": r"```[\s\S]*?(?:```|\Z)|~~~[\s\S]*?(?:~~~|\Z)|`[^`\n]+`",
        "url": r"(?:https?://|www\.)[^\s<>\"']+",
        "email": r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b",
        "quote": r"(?m)^\s*>[^\n]*|\"[^\"\n]+\"|“[^”\n]+”|‘(?:[^’\n]|(?<=\w)’(?=\w))+’|(?<!\w)'(?:[^'\n]|(?<=\w)'(?=\w))+'(?!\w)",
        "identifier": r"\b\w+_\w+\b|\b[a-z]+(?:[A-Z][a-z0-9]+)+\b|\b[A-Z][a-z]+(?:[A-Z][a-z0-9]+)+\b",
    }
    spans = [
        {"start": m.start(), "end": m.end(), "kind": kind}
        for kind, pattern in patterns.items()
        for m in re.finditer(pattern, text)
    ]
    for span in explicit or []:
        if not (
            isinstance(span.get("start"), int)
            and isinstance(span.get("end"), int)
            and 0 <= span["start"] < span["end"] <= len(text)
        ):
            raise ValueError("Invalid explicit protected span")
        spans.append({"start": span["start"], "end": span["end"], "kind": "explicit"})
    return sorted(spans, key=lambda s: (s["start"], s["end"]))


def touches_protected(finding: dict, spans: list[dict]) -> bool:
    a, b = finding["start"], finding["end"]
    return any(
        (s["start"] < a < s["end"]) if a == b else (a < s["end"] and b > s["start"]) for s in spans
    )


def validate_finding(
    text: str,
    finding: Finding,
    rules: dict,
    policy: dict,
    available_references: list[dict] | None = None,
) -> dict:
    f = finding.model_dump()
    available = {(r["document_id"], r["passage_id"]): r for r in available_references or []}
    citations = []
    for citation in f["source_citations"]:
        key = (citation["document_id"], citation["passage_id"])
        if key not in available:
            raise ValueError("Finding cites a reference passage that was not supplied")
        citations.append({k: v for k, v in available[key].items() if k != "text"})
    f["source_citations"] = citations
    f["citation_status"] = (
        "model_citation_requires_review" if citations else "no_retrieved_source_cited"
    )
    if not 0 <= f["start"] <= f["end"] <= len(text):
        raise ValueError("Finding offsets do not match immutable source text")
    if text[f["start"] : f["end"]] != f["text"]:
        if f["text"] and text.startswith(f["text"], f["start"]):
            f["span_normalization"] = {
                "reported_end": f["end"],
                "method": "exact_text_at_reported_start",
            }
            f["end"] = f["start"] + len(f["text"])
        else:
            raise ValueError("Finding offsets do not match immutable source text")
    if f["text"] == f["replacement"]:
        raise ValueError("Finding must propose a change")
    if f["rule_id"] not in rules:
        raise ValueError("Unknown rule identifier")
    rule = rules[f["rule_id"]]
    if f["compliance"] != rule["compliance"]:
        raise ValueError("Finding compliance does not match rule")
    setting = rule.get("policy_setting")
    suppressed = policy.get("settings", {}).get("serial_comma") == "either" and (
        f["rule_id"] == "STYLE.SERIAL_COMMA" or changes_serial_comma(text, f)
    )
    if setting:
        value = policy["settings"][setting]
        if value in {"allow", "either"} and not suppressed:
            raise ValueError("Finding refers to a disabled policy rule")
    if f["rule_id"].endswith(".OTHER") or rule.get("requires_review"):
        f["requires_review"] = True
    f.update(
        category=rule["category"],
        subtype=rule["subtype"],
        reference=rule.get("reference"),
        authority=rule.get("authority", "local_policy"),
        authority_role=rule.get("authority_role"),
        primary_authority=rule.get("primary_authority"),
        primary_rule_verified=rule.get("primary_rule_verified", False),
        evidence_status=rule.get("evidence_status", "legacy_local_policy"),
        references=rule.get("references", []),
        operation="insert"
        if f["start"] == f["end"]
        else "delete"
        if not f["replacement"]
        else "replace",
    )
    if suppressed:
        f["suppressed_by_policy"] = "serial_comma_optional"
        f["policy_reason"] = "Explicit user preference: do not impose or remove serial commas."
    return f


def changes_serial_comma(text: str, finding: dict) -> bool:
    """Catch list-comma edits, including whole-span proposals under another rule ID.

    This is a conservative surface guard, not a complete syntactic parser. A
    comma before an overt pronoun-led clause is distinguished from a list comma.
    """
    new = text[: finding["start"]] + finding["replacement"] + text[finding["end"] :]

    def list_position(value: str, position: int) -> bool:
        suffix = re.match(r",\s*(?:and|or|nor)\b\s*(.*)", value[position:], re.IGNORECASE)
        if not suffix:
            return False
        if re.match(r"(?:I|you|he|she|it|we|they|there)\b\s+\w", suffix[1], re.IGNORECASE):
            return False
        prefix = re.split(r"[.!?;:\n]", value[:position])[-1]
        return "," in prefix

    for tag, a, b, c, d in SequenceMatcher(a=text, b=new, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        if any(text[i] == "," and list_position(text, i) for i in range(a, b)):
            return True
        if any(new[i] == "," and list_position(new, i) for i in range(c, d)):
            return True
    return False


def overlap(a: dict, b: dict) -> bool:
    if a["start"] == a["end"] and b["start"] == b["end"]:
        return a["start"] == b["start"]
    if a["start"] == a["end"]:
        return b["start"] < a["start"] < b["end"]
    if b["start"] == b["end"]:
        return a["start"] < b["start"] < a["end"]
    return a["start"] < b["end"] and b["start"] < a["end"]


def reconcile(findings: list[dict], protected: list[dict]) -> list[dict]:
    unique = {}
    for f in findings:
        if f.get("suppressed_by_policy"):
            continue
        key = (f["start"], f["end"], f["replacement"])
        if key in unique:
            existing = unique[key]
            existing["provenance"] = sorted(set(existing["provenance"] + f["provenance"]))
            existing["secondary_tags"] = sorted(
                set(existing["secondary_tags"] + f["secondary_tags"] + [f["rule_id"]])
            )
            existing["requires_review"] |= f["requires_review"]
        else:
            unique[key] = dict(f)
    rows = sorted(unique.values(), key=lambda f: (f["start"], f["end"], f["replacement"]))
    for i, f in enumerate(rows):
        f["blocked_reason"] = "protected_span" if touches_protected(f, protected) else None
        if any(overlap(f, g) for j, g in enumerate(rows) if i != j):
            f["blocked_reason"] = "conflicting_edits"
        if f["blocked_reason"]:
            f["requires_review"] = True
        f["review_status"] = "needs_review" if f["requires_review"] else "unreviewed"
    return rows


def apply_edits(text: str, findings: list[dict]) -> str:
    edits = [
        f
        for f in findings
        if not f.get("blocked_reason")
        and not f.get("suppressed_by_policy")
        and not f["requires_review"]
        and f.get("review_status") != "rejected"
    ]
    for i, f in enumerate(edits):
        if text[f["start"] : f["end"]] != f["text"] or any(overlap(f, g) for g in edits[i + 1 :]):
            raise ValueError("Unsafe edit set")
    for f in sorted(edits, key=lambda f: (f["start"], f["end"]), reverse=True):
        text = text[: f["start"]] + f["replacement"] + text[f["end"] :]
    return text


def utf16_to_codepoint(text: str, offset: int) -> int:
    raw = text.encode("utf-16-le")
    if offset < 0 or offset * 2 > len(raw):
        raise ValueError("LanguageTool offset out of range")
    return len(raw[: offset * 2].decode("utf-16-le"))
