"""Compact model transport; persisted findings retain the full public schema."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt

from .annotations import BatchResponse, Finding

Location = StrictInt | Literal["start", "end"] | tuple[Literal["before", "after"], str, StrictInt]
Edit = tuple[str, str, str, Location, str, StrictBool, list[StrictInt], list[str]]


class CompactResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    messages: list[tuple[str, list[Edit]]]


def compact_inputs(
    bundle: dict, targets: list[dict], phase: str, previous: dict
) -> tuple[dict, dict]:
    rules = {
        key: {
            name: value
            for name, value in rule.items()
            if name
            in {
                "category",
                "subtype",
                "compliance",
                "definition",
                "policy_setting",
                "requires_review",
                "authority_role",
                "evidence_status",
                "policy_override",
            }
        }
        for key, rule in bundle["taxonomy"]["rules"].items()
    }
    for key, rule in bundle["taxonomy"]["rules"].items():
        if rule.get("references"):
            rules[key]["supporting_guidance"] = [
                {k: v for k, v in reference.items() if k in {"id", "guidance", "locator"}}
                for reference in rule["references"]
            ]
    # Bibliographic records and hashes stay in the frozen bundle and final report.
    catalogue = {
        key: {k: v for k, v in source.items() if k in {"title", "edition", "role", "local_extents"}}
        for key, source in bundle.get("references", {}).get("sources", {}).items()
    }
    passages, indices, available, wire_targets = {}, {}, {}, []
    for target in targets:
        refs = {}
        for reference in target.get("reference_excerpts", []):
            identity = tuple(
                reference.get(k)
                for k in ("document_id", "passage_id", "excerpt_start", "excerpt_end")
            )
            if identity not in indices:
                index = len(indices) + 1
                indices[identity] = index
                passages[str(index)] = {
                    k: v
                    for k, v in reference.items()
                    if k
                    in {
                        "source_id",
                        "title",
                        "edition",
                        "extent",
                        "locator",
                        "text",
                        "text_provenance",
                    }
                }
            refs[indices[identity]] = reference
        available[target["message_id"]] = refs
        wire_targets.append(
            {
                **{k: v for k, v in target.items() if k != "reference_excerpts"},
                "reference_ids": list(refs),
            }
        )
    # Keep the shared prefix byte-identical between phases and batches.
    payload = {
        "policy": bundle["policy"],
        "rulebook": rules,
        "reference_catalogue": catalogue,
        "response_schema": CompactResponse.model_json_schema(),
        "wire_format": "anchored-v1",
        "phase": phase,
        "reference_passages": passages,
        "targets": wire_targets,
    }
    if phase == "verification":
        payload["proposals"] = {
            key: {
                "corrected": value["corrected"],
                "findings": [
                    {
                        k: v
                        for k, v in finding.items()
                        if k
                        in {
                            "start",
                            "end",
                            "text",
                            "replacement",
                            "rule_id",
                            "explanation",
                            "requires_review",
                        }
                    }
                    for finding in value["findings"]
                ],
            }
            for key, value in previous.items()
            if key in available
        }
    return payload, available


def occurrence_start(text: str, anchor: str, occurrence: int) -> int:
    if not anchor or occurrence < 1:
        raise ValueError("Finding offsets do not match immutable source text")
    start = -1
    for _ in range(occurrence):
        start = text.find(anchor, start + 1)
        if start < 0:
            raise ValueError("Finding offsets do not match immutable source text")
    return start


def decode_compact(
    content: str, targets: list[dict], rules: dict, available: dict
) -> BatchResponse:
    compact = CompactResponse.model_validate_json(content)
    originals = {t["message_id"]: t["original"] for t in targets}
    ids = [key for key, _ in compact.messages]
    if len(ids) != len(originals) or set(ids) != set(originals):
        raise ValueError("Missing, duplicated or unknown target IDs")
    messages = []
    for key, edits in compact.messages:
        original, findings = originals[key], []
        for rule_id, text, replacement, location, explanation, review, refs, tags in edits:
            if rule_id not in rules:
                raise ValueError("Unknown rule identifier")
            if text:
                if type(location) is not int:
                    raise ValueError("Finding offsets do not match immutable source text")
                start = occurrence_start(original, text, location)
            elif location in ("start", "end"):
                start = 0 if location == "start" else len(original)
            elif isinstance(location, tuple):
                side, anchor, occurrence = location
                start = occurrence_start(original, anchor, occurrence)
                if side == "after":
                    start += len(anchor)
            else:
                raise ValueError("Finding offsets do not match immutable source text")
            citations = []
            for ref in refs:
                if ref not in available[key]:
                    raise ValueError("Finding cites a reference passage that was not supplied")
                passage = available[key][ref]
                citations.append({k: passage[k] for k in ("document_id", "passage_id")})
            findings.append(
                Finding(
                    start=start,
                    end=start + len(text),
                    text=text,
                    replacement=replacement,
                    rule_id=rule_id,
                    compliance=rules[rule_id]["compliance"],
                    explanation=explanation,
                    requires_review=review,
                    source_citations=citations,
                    secondary_tags=tags,
                )
            )
        messages.append({"message_id": key, "findings": findings})
    return BatchResponse(messages=messages)
