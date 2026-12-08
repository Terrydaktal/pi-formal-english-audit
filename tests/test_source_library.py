from __future__ import annotations

import asyncio
import json
import sqlite3
import zipfile
from pathlib import Path

import pytest

from formal_english_audit.annotations import Finding, validate_finding
from formal_english_audit.config import Settings, load_assets
from formal_english_audit.references import coverage_report
from formal_english_audit.source_library import (
    add_document,
    document_units,
    library_path,
    list_documents,
    materialize,
    search,
)
from formal_english_audit.storage import create_run, get_message, run_dir
from formal_english_audit.worker import work


def register(path, text, source="CGEL_2002", extent="preview"):
    path.write_text(text)
    return add_document(path, source, load_assets(Settings())["references"], extent)


def test_reference_snapshots_remain_unchanged_and_search_is_run_scoped(isolated):
    path = isolated / "source.txt"
    first = register(path, "Subject verb agreement. A plural subject normally takes a plural verb.")
    frozen = load_assets(Settings())
    second = register(path, "Additional agreement commentary.", "CGEU_2004", "full")
    assert Path(first["path"]).read_text().startswith("Subject verb")
    assert first["id"] != second["id"]
    results = search("agreement", snapshot=frozen["library_snapshot"])
    assert {p["source_id"] for p in results} == {"CGEL_2002"}
    assert all(p["extent"] == "preview" for p in results)
    assert len(search("agreement")) == 2
    assert search("agreement", snapshot=[]) == []
    assert materialize([{k: v for k, v in p.items() if k != "text"} for p in results]) == results
    assert coverage_report(frozen)["primary_book_rules_verified"] == 0
    assert len(coverage_report(frozen)["library"]) == 1


def test_frontmatter_is_not_used_as_rule_evidence_and_query_is_literal(isolated):
    register(
        isolated / "front.txt",
        "Agreement chapter 4. Contents and acknowledgements.",
        extent="frontmatter",
    )
    assert list_documents()[0]["extent"] == "frontmatter"
    assert search("agreement") == []
    register(isolated / "sample.txt", "Agreement in number and person.")
    assert len(search('agreement " OR * NEAR( )) --')) == 1
    assert search("agreement", source_id="CGEU_2004") == []


@pytest.mark.parametrize(
    "word,query", [("inﬁnitive", "infinitive"), ("oﬃce", "office"), ("reﬂexive", "reflexive")]
)
def test_ligatures_are_searchable_without_rewriting_quoted_notation(isolated, word, query):
    path = isolated / "ligatures.txt"
    source = "Preamble " * 350 + f"The {word} example contains xᵢ and an asterisk *."
    register(path, source, "CGEU_2004")
    results = search(query, source_id="CGEU_2004", limit=1)
    assert results
    result = results[0]
    assert word in result["text"] and "xᵢ" in result["text"] and "*" in result["text"]
    assert result["excerpt_start"] == source.index(word) - 150
    assert source[result["excerpt_start"] : result["excerpt_end"]] == result["text"]
    assert search(word, source_id="CGEU_2004")[0]["text"] == result["text"]
    assert path.read_text() == source


def test_legacy_ligature_index_rebuild_preserves_passages_and_hashes(isolated):
    document = register(isolated / "legacy.txt", "An inﬁnitive follows to.", "CGEU_2004")
    with sqlite3.connect(library_path()) as db:
        original = db.execute(
            "SELECT id,text,sha256 FROM passages WHERE document_id=?", (document["id"],)
        ).fetchone()
        db.execute("CREATE TABLE IF NOT EXISTS library_metadata(key TEXT PRIMARY KEY,value TEXT)")
        db.execute("DELETE FROM library_metadata WHERE key='search_text_version'")
        db.execute("UPDATE passage_search SET text=? WHERE rowid=?", (original[1], original[0]))
    register(isolated / "extra.txt", "A separate reference paragraph.", "CGEL_2002")
    result = search("infinitive", source_id="CGEU_2004")[0]
    assert result["document_id"] == document["id"] and result["passage_id"] == original[0]
    assert result["passage_sha256"] == original[2] and result["text"] == original[1]


def test_reference_corruption_is_detected_instead_of_inventing_a_citation(isolated):
    document = register(isolated / "source.txt", "Agreement in number.")
    result = search("agreement")
    Path(document["path"]).write_text("Changed document")
    with pytest.raises(ValueError, match="document has changed"):
        register(isolated / "source.txt", "Agreement in number.")
    with sqlite3.connect(library_path()) as db:
        db.execute("UPDATE passages SET text='Changed passage'")
        db.commit()
    with pytest.raises(ValueError, match="missing or changed"):
        materialize(result)


def test_ocr_provenance_survives_library_migration_retrieval_and_citation(isolated):
    path = isolated / "source.txt"
    original = register(path, "The plural subject results requires a plural verb.")
    with sqlite3.connect(library_path()) as db:
        db.execute("ALTER TABLE documents DROP COLUMN text_provenance")
    assert list_documents()[0]["text_provenance"] == {}
    assert search("plural subject")[0]["text_provenance"] == {}
    provenance = {
        "method": "ocr",
        "engine": "fixture OCR",
        "original_pdf_sha256": "a" * 64,
        "note": "Grammatical notation requires visual checking.",
    }
    document = add_document(
        path, "CGEL_2002", load_assets(Settings())["references"], "full", text_provenance=provenance
    )
    assert document["id"] != original["id"]
    assert document["text_provenance"] == provenance
    results = search("plural subject", snapshot=[document])
    assert results[0]["text_provenance"] == provenance
    assert materialize([{k: v for k, v in r.items() if k != "text"} for r in results]) == results
    bundle = load_assets(Settings())
    assert bundle["references"]["sources"]["CGEL_2002"]["full_text_available"]
    assert "CGEL_2002" not in {
        s["source_id"] for s in coverage_report(bundle)["full_editions_missing"]
    }
    finding = Finding(
        start=12,
        end=17,
        text="shows",
        replacement="show",
        rule_id="AGR.SUBJECT_VERB",
        compliance="standard_english_error",
        explanation="Plural agreement.",
        requires_review=False,
        source_citations=[{"document_id": document["id"], "passage_id": results[0]["passage_id"]}],
    )
    validated = validate_finding(
        "The results shows.", finding, bundle["taxonomy"]["rules"], bundle["policy"], results
    )
    assert validated["source_citations"][0]["text_provenance"] == provenance
    assert validated["primary_rule_verified"] is False


def test_epub_spine_order_and_pdf_page_locators(isolated):
    epub = isolated / "sample.epub"
    with zipfile.ZipFile(epub, "w") as archive:
        archive.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="book/content.opf"/></rootfiles></container>',
        )
        archive.writestr(
            "book/content.opf",
            '<package><manifest><item id="b" href="b.xhtml"/><item id="a" href="a.xhtml"/></manifest><spine><itemref idref="a"/><itemref idref="b"/></spine></package>',
        )
        archive.writestr(
            "book/a.xhtml",
            "<html><body><p>Subject agreement.</p><script>hidden</script></body></html>",
        )
        archive.writestr("book/b.xhtml", "<html><body><p>Second section.</p></body></html>")
    units = list(document_units(epub))
    assert [u[0] for u in units] == ["EPUB section book/a.xhtml", "EPUB section book/b.xhtml"]
    assert units[0][1].strip() == "Subject agreement."
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=500, height=500)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 30 400 Td (Subject agreement.) Tj ET")
    page[NameObject("/Contents")] = stream
    pdf = isolated / "sample.pdf"
    writer.write(pdf)
    assert list(document_units(pdf)) == [("PDF page 1", "Subject agreement.")]


def test_model_citations_must_refer_to_supplied_passages(isolated):
    register(
        isolated / "source.txt",
        "A plural subject normally takes a plural verb; results shows is nonstandard.",
    )
    supplied = search("plural subject")
    b = load_assets(Settings())
    f = Finding(
        start=12,
        end=17,
        text="shows",
        replacement="show",
        rule_id="AGR.SUBJECT_VERB",
        compliance="standard_english_error",
        explanation="Plural agreement.",
        requires_review=False,
        source_citations=[
            {"document_id": supplied[0]["document_id"], "passage_id": supplied[0]["passage_id"]}
        ],
    )
    with pytest.raises(ValueError, match="not supplied"):
        validate_finding("The results shows.", f, b["taxonomy"]["rules"], b["policy"])
    validated = validate_finding(
        "The results shows.", f, b["taxonomy"]["rules"], b["policy"], supplied
    )
    assert validated["source_citations"][0]["locator"] == "Text section 1"
    assert "text" not in validated["source_citations"][0]
    assert not validated["primary_rule_verified"]
    assert validated["citation_status"] == "model_citation_requires_review"


def test_every_analysis_pass_receives_references_and_exports_do_not_duplicate_text(
    isolated, settings, backend_server
):
    passage = "The plural subject results requires the plural verb show."
    register(isolated / "source.txt", passage)
    source = isolated / "messages.jsonl"
    source.write_text(json.dumps({"text": "The results shows that I should of checked."}) + "\n")
    path = run_dir(create_run(source, settings)["run_id"])
    asyncio.run(work(path))
    assert get_message(path, 1)["status"] == "complete"
    for call in backend_server["calls"]:
        assert call["targets"][0]["reference_excerpts"][0]["text"] == passage
    history = get_message(path, 1)["passes"]["references"]
    assert history and "text" not in history[0]
    report = json.loads((path / "coverage.json").read_text())
    assert report["library"][0]["extent"] == "preview"
    assert report["rule_coverage"]["AGR.SUBJECT_VERB"]["references"]
    assert passage not in (path / "messages.jsonl").read_text()
