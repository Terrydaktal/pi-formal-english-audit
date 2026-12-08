from __future__ import annotations

import copy
from collections import Counter


def attach_references(taxonomy: dict, policy: dict, catalogue: dict) -> dict:
    """Separate a selected authority from verified support for an individual rule."""
    result = copy.deepcopy(taxonomy)
    authorities = policy.get("authorities", {})
    sources = catalogue["sources"]
    for role, source in authorities.items():
        if source not in sources:
            raise ValueError(f"Unknown reference authority for {role}")
    for rule_id, rule in result["rules"].items():
        role = "grammar"
        if rule["compliance"] == "formal_register":
            role = "register"
        elif rule["compliance"] == "house_style" or rule["category"] == "orthography":
            role = "editorial"
        elif rule["category"] == "lexical_usage":
            role = "usage"
        source_id = authorities.get(role)
        primary = sources.get(source_id, {})
        rule["authority_role"] = role
        rule["primary_authority"] = {
            "id": source_id,
            "title": primary.get("title"),
            "edition": primary.get("edition"),
        }
        rule["primary_rule_verified"] = False
        rule["references"] = []
        rule["check_method"] = "llm_with_independent_checker_candidates"
        rule["evidence_status"] = "requires_source_verification"
        rule["authority"] = "model_judgement"
        rule["reference"] = None
        guidance = catalogue.get("verified_guidance", {}).get(rule_id)
        if guidance:
            support = sources[guidance["source"]]
            rule["references"].append(
                {
                    "id": guidance["source"],
                    "title": support["title"],
                    "edition": support["edition"],
                    "url": support["url"],
                    "locator": guidance["locator"],
                    "guidance": guidance["guidance"],
                    "verification": "verified_supporting_guidance",
                }
            )
            rule["evidence_status"] = "verified_supporting_reference"
            rule["authority"] = "supporting_reference"
            rule["reference"] = support["url"]
        if role == "register":
            rule["evidence_status"] = "local_policy"
            rule["authority"] = "local_policy"
        if rule_id in {"STYLE.SERIAL_COMMA", "STYLE.CLARITY"}:
            rule["evidence_status"] = "user_override"
            rule["authority"] = "user_preference"
            rule["policy_override"] = policy.get("overrides", {}).get("serial_comma")
    return result


def coverage_report(bundle: dict, full: bool = False, rule_id: str | None = None) -> dict:
    rules = bundle["taxonomy"]["rules"]
    if rule_id is not None and rule_id not in rules:
        raise ValueError("Unknown rule identifier")
    coverage = {
        key: {
            "category": r["category"],
            "authority_role": r.get("authority_role", "unspecified"),
            "primary_authority": r.get("primary_authority"),
            "evidence_status": r.get("evidence_status", "legacy_local_policy"),
            "primary_rule_verified": r.get("primary_rule_verified", False),
            "references": r.get("references", []),
            "check_method": r.get("check_method", "llm"),
            "enabled": not (
                r.get("policy_setting")
                and bundle["policy"]["settings"].get(r["policy_setting"]) in {"allow", "either"}
            ),
        }
        for key, r in rules.items()
    }
    result = {
        "policy_id": bundle["policy"]["id"],
        "policy_version": bundle["policy"]["version"],
        "taxonomy_version": bundle["taxonomy"]["version"],
        "prompt_version": bundle["prompt_version"],
        "authorities": bundle["policy"].get("authorities", {}),
        "overrides": bundle["policy"].get("overrides", {}),
        "rules": len(rules),
        "evidence_counts": dict(Counter(r["evidence_status"] for r in coverage.values())),
        "primary_book_rules_verified": sum(r["primary_rule_verified"] for r in coverage.values()),
        "sources": bundle.get("references", {}).get("sources", {}),
        "library": bundle.get("library_snapshot", []),
        "full_editions_missing": [
            {
                "source_id": source_id,
                "title": source["title"],
                "access_url": source.get("licensed_access_url", source.get("url")),
            }
            for source_id in dict.fromkeys(bundle["policy"].get("authorities", {}).values())
            if (source := bundle.get("references", {}).get("sources", {}).get(source_id))
            and not source.get("full_text_available")
        ],
        "scope": "Selected authorities do not imply possession or complete implementation of their full texts. Supporting web guidance is identified separately.",
    }
    if rule_id:
        result["rule"] = dict(coverage[rule_id], rule_id=rule_id)
    elif full:
        result["rule_coverage"] = coverage
    return result
