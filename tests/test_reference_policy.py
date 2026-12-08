from __future__ import annotations

import asyncio
import json

import pytest
import yaml

from formal_english_audit.annotations import Finding, apply_edits, reconcile, validate_finding
from formal_english_audit.config import Settings, load_assets
from formal_english_audit.references import coverage_report
from formal_english_audit.storage import create_run, get_message, run_dir, summary
from formal_english_audit.worker import work


def annotation(text, replacement, rule_id="PUNCT.COMMA", compliance="standard_english_error"):
    start = text.index(" and")
    return Finding(
        start=start,
        end=start,
        text="",
        replacement=replacement,
        rule_id=rule_id,
        compliance=compliance,
        explanation="Fixture punctuation proposal.",
        requires_review=False,
    )


def test_default_policy_never_requires_or_forbids_serial_comma():
    bundle = load_assets(Settings())
    assert bundle["policy"]["settings"]["serial_comma"] == "either"
    assert bundle["policy"]["overrides"]["serial_comma"]["source"] == "user_preference"


@pytest.mark.parametrize(
    "source", ["I bought apples, pears and plums.", "We need red, white and blue."]
)
def test_serial_comma_cannot_be_forced_through_generic_punctuation_rule(source):
    b = load_assets(Settings())
    result = validate_finding(source, annotation(source, ","), b["taxonomy"]["rules"], b["policy"])
    assert result["suppressed_by_policy"] == "serial_comma_optional"
    result["provenance"] = ["test"]
    findings = reconcile([result], [])
    assert findings == []
    assert apply_edits(source, [result]) == source


def test_each_rule_has_an_explicit_authority_and_evidence_status():
    b = load_assets(Settings())
    authorities = b["policy"]["authorities"]
    assert authorities["grammar"] == "CGEL_2002"
    assert authorities["usage"] == "CGEU_2004"
    assert authorities["editorial"] == "OGS_2002"
    assert b["references"]["sources"]["OGS_2002"]["title"] == "The Oxford Guide to Style"
    assert b["references"]["sources"]["OGS_2002"]["edition"] == "First edition, 2002"
    assert b["references"]["sources"]["NHR_2014"]["edition"] == "Second edition, 2014"
    assert authorities["register"] == "LOCAL_REGISTER"
    for rule in b["taxonomy"]["rules"].values():
        assert rule["authority_role"] in authorities
        assert rule["evidence_status"]
    sva = b["taxonomy"]["rules"]["AGR.SUBJECT_VERB"]
    assert sva["primary_authority"]["id"] == "CGEL_2002"
    assert not sva["primary_rule_verified"]
    assert sva["references"][0]["locator"] == "Subject–verb agreement"


@pytest.mark.parametrize(
    "source,corrected",
    [
        ("I bought apples, pears, and plums.", "I bought apples, pears and plums."),
        ("I invited her, him and you.", "I invited her, him, and you."),
        ("We need red, white or blue.", "We need red, white, or blue."),
    ],
)
def test_serial_comma_changes_are_suppressed_even_in_whole_message_rewrites(source, corrected):
    b = load_assets(Settings())
    f = Finding(
        start=0,
        end=len(source),
        text=source,
        replacement=corrected,
        rule_id="PUNCT.COMMA",
        compliance="standard_english_error",
        explanation="Fixture punctuation proposal.",
        requires_review=False,
    )
    result = validate_finding(source, f, b["taxonomy"]["rules"], b["policy"])
    assert result["suppressed_by_policy"] == "serial_comma_optional"
    assert apply_edits(source, [result]) == source


def test_other_comma_functions_and_reviewable_rephrasing_are_retained():
    b = load_assets(Settings())
    for source, corrected in [
        ("However I left.", "However, I left."),
        (
            "When I left, it was dark and I took a torch.",
            "When I left, it was dark, and I took a torch.",
        ),
    ]:
        f = Finding(
            start=0,
            end=len(source),
            text=source,
            replacement=corrected,
            rule_id="PUNCT.COMMA",
            compliance="standard_english_error",
            explanation="Fixture punctuation proposal.",
            requires_review=False,
        )
        assert not validate_finding(source, f, b["taxonomy"]["rules"], b["policy"]).get(
            "suppressed_by_policy"
        )
    source = "I thanked my parents, Sam and Pat."
    f = Finding(
        start=0,
        end=len(source),
        text=source,
        replacement="I thanked Sam and Pat, who are my parents.",
        rule_id="STYLE.CLARITY",
        compliance="house_style",
        explanation="Context is needed to resolve the relationship.",
        requires_review=False,
    )
    result = validate_finding(source, f, b["taxonomy"]["rules"], b["policy"])
    assert result["requires_review"]
    assert apply_edits(source, [result]) == source


def test_conflicting_policy_override_is_rejected(isolated):
    profile = load_assets(Settings())["policy"]
    profile["settings"]["serial_comma"] = "required"
    path = isolated / "invalid.yaml"
    path.write_text(yaml.safe_dump(profile))
    with pytest.raises(ValueError, match="explicit user override"):
        load_assets(Settings(policy=str(path)))


def test_suppressed_style_proposals_do_not_hide_real_errors_or_disappear_from_history(
    isolated, settings, monkeypatch
):
    from conftest import ORACLE, finding

    source = "He don't like apples, pears and plums."
    index = source.index(" and")
    monkeypatch.setitem(
        ORACLE,
        source,
        [
            finding(3, 8, "don't", "does not", "AGR.SUBJECT_VERB"),
            finding(index, index, "", ",", "PUNCT.COMMA"),
        ],
    )
    input_file = isolated / "messages.jsonl"
    input_file.write_text(json.dumps({"text": source}) + "\n")
    path = run_dir(create_run(input_file, settings)["run_id"])
    asyncio.run(work(path))
    message = get_message(path, 1)
    assert message["corrected"] == "He does not like apples, pears and plums."
    assert summary(path)["findings"] == 1
    assert message["passes"]["verification"][1]["suppressed_by_policy"]
    coverage = coverage_report(load_assets(settings), full=True)
    assert coverage["rule_coverage"]["STYLE.SERIAL_COMMA"]["enabled"] is False
    assert coverage["overrides"]["serial_comma"]["setting"] == "either"
