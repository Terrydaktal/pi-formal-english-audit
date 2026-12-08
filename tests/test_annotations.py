from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from formal_english_audit.annotations import (
    Finding,
    apply_edits,
    protected_spans,
    reconcile,
    utf16_to_codepoint,
    validate_finding,
)
from formal_english_audit.config import Settings, load_assets


def validated(**changes):
    value = {
        "start": 0,
        "end": 2,
        "text": "He",
        "replacement": "She",
        "rule_id": "PRON.CASE",
        "compliance": "standard_english_error",
        "explanation": "Example",
        "requires_review": False,
        "secondary_tags": [],
    }
    value.update(changes)
    bundle = load_assets(Settings())
    f = validate_finding(
        "He goes.", Finding(**value), bundle["taxonomy"]["rules"], bundle["policy"]
    )
    f["provenance"] = ["test"]
    return f


def test_unicode_insertions_and_multiple_edits():
    source = "😀 café goes"
    findings = [
        {"start": 7, "end": 11, "text": "goes", "replacement": "go", "requires_review": False},
        {"start": 11, "end": 11, "text": "", "replacement": ".", "requires_review": False},
    ]
    assert apply_edits(source, findings) == "😀 café go."
    assert apply_edits(source, [findings[0]]) == "😀 café go"
    assert utf16_to_codepoint(source, 3) == 2
    with pytest.raises(UnicodeDecodeError):
        utf16_to_codepoint(source, 1)


def test_exact_offsets_unknown_rules_and_compliance():
    for kwargs in [
        {"start": 1},
        {"end": 999},
        {"rule_id": "made_up"},
        {"compliance": "house_style"},
    ]:
        with pytest.raises(ValueError):
            validated(**kwargs)


def test_deduplicate_provenance_conflicts_and_review():
    a = validated()
    b = dict(a, provenance=["other"])
    merged = reconcile([a, b], [])
    assert len(merged) == 1 and merged[0]["provenance"] == ["other", "test"]
    conflict = reconcile([a, dict(a, replacement="They")], [])
    assert all(f["blocked_reason"] == "conflicting_edits" for f in conflict)
    assert apply_edits("He goes.", conflict) == "He goes."
    uncertain = reconcile([dict(a, requires_review=True)], [])
    assert apply_edits("He goes.", uncertain) == "He goes."


def test_protected_code_quotes_urls_identifiers():
    text = 'Use `foo_bar` at https://example.org. "He goes."\n> quoted\n```\nHe goes.\n```'
    spans = protected_spans(text)
    assert {s["kind"] for s in spans} >= {"code", "url", "quote", "identifier"}
    start = text.index("He goes.")
    f = dict(validated(), start=start, end=start + 2)
    blocked = reconcile([f], spans)
    assert blocked[0]["blocked_reason"] == "protected_span"
    assert apply_edits(text, blocked) == text


@pytest.mark.parametrize("text", ["He said 'I can't attend.'", "He said ‘I can’t attend.’"])
def test_single_quoted_source_with_internal_apostrophes_is_protected(text):
    spans = protected_spans(text)
    expected_start = text.index("I")
    expected_end = text.index("attend") + 6
    assert any(
        s["kind"] == "quote" and s["start"] < expected_start and s["end"] > expected_end
        for s in spans
    )


@given(
    st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=100),
    st.text(max_size=10),
)
def test_insertion_round_trip_unicode(source, replacement):
    f = {
        "start": len(source),
        "end": len(source),
        "text": "",
        "replacement": replacement,
        "requires_review": False,
    }
    assert apply_edits(source, [f]) == source + replacement


def test_disabled_policy_rules_and_other_review():
    b = load_assets(Settings())
    policy = dict(b["policy"], settings=dict(b["policy"]["settings"], contractions="allow"))
    f = Finding(
        start=0,
        end=1,
        text="I",
        replacement="We",
        rule_id="REG.CONTRACTION",
        compliance="formal_register",
        explanation="test",
        requires_review=False,
    )
    with pytest.raises(ValueError):
        validate_finding("I", f, b["taxonomy"]["rules"], policy)
    f = f.model_copy(update={"rule_id": "REG.OTHER"})
    assert validate_finding("I", f, b["taxonomy"]["rules"], policy)["requires_review"]
