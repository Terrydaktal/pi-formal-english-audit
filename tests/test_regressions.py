from formal_english_audit.annotations import Finding, validate_finding
from formal_english_audit.config import Settings, load_assets


def test_qwen_contraction_end_offset_is_anchored_and_recorded():
    """Live synthetic trial: Qwen returned end=6 for can't at 2:7."""
    source = "I can't attend."
    f = Finding(
        start=2,
        end=6,
        text="can't",
        replacement="cannot",
        rule_id="REG.CONTRACTION",
        compliance="formal_register",
        explanation="Expand local-policy contraction.",
        requires_review=False,
    )
    b = load_assets(Settings())
    result = validate_finding(source, f, b["taxonomy"]["rules"], b["policy"])
    assert result["start"] == 2 and result["end"] == 7
    assert result["span_normalization"] == {
        "reported_end": 6,
        "method": "exact_text_at_reported_start",
    }
    assert source[result["start"] : result["end"]] == result["text"]
