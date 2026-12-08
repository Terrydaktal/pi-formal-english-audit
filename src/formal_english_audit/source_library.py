from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import zipfile
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree

from .config import data_root

EXTRACTOR_VERSION = "pypdf-fonttools-v1"
SEARCH_TEXT_VERSION = "latin_ligatures_v1"
LIGATURES = str.maketrans(
    {"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "st", "ﬆ": "st"}
)


def searchable_text(text: str) -> str:
    """Expand typographic Latin ligatures only in the search projection."""
    return text.translate(LIGATURES)


def ensure_search_index(db):
    db.execute("CREATE TABLE IF NOT EXISTS library_metadata(key TEXT PRIMARY KEY,value TEXT)")
    version = db.execute(
        "SELECT value FROM library_metadata WHERE key='search_text_version'"
    ).fetchone()
    if version and version[0] == SEARCH_TEXT_VERSION:
        return
    db.execute("DELETE FROM passage_search")
    db.executemany(
        "INSERT INTO passage_search(rowid,text) VALUES(?,?)",
        ((row[0], searchable_text(row[1])) for row in db.execute("SELECT id,text FROM passages")),
    )
    db.execute(
        "INSERT OR REPLACE INTO library_metadata VALUES('search_text_version',?)",
        (SEARCH_TEXT_VERSION,),
    )


def matching_positions(text: str, terms: list[str]) -> list[int]:
    expanded = searchable_text(text)
    positions = [
        match.start()
        for term in terms
        for match in re.finditer(re.escape(term), expanded, re.IGNORECASE)
    ]
    if expanded == text:
        return positions
    original_positions = [i for i, char in enumerate(text) for _ in searchable_text(char)]
    return [original_positions[i] for i in positions]


def library_path() -> Path:
    return data_root() / "references" / "library.sqlite"


def list_documents() -> list[dict]:
    path = library_path()
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return [
            decode_document(r)
            for r in db.execute("SELECT * FROM documents ORDER BY source_id,id")
            if dict(r).get("extractor") == EXTRACTOR_VERSION
        ]


def decode_document(row) -> dict:
    document = dict(row)
    document["text_provenance"] = json.loads(document.get("text_provenance") or "{}")
    return document


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        if tag in {"p", "div", "br", "h1", "h2", "h3", "li"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def document_units(path: Path):
    if path.suffix.lower() == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(path)
        if reader.is_encrypted:
            raise ValueError("The PDF is encrypted; supply an accessible licensed text copy")
        for page, content in enumerate(reader.pages, 1):
            yield f"PDF page {page}", content.extract_text() or ""
    elif path.suffix.lower() == ".epub":
        with zipfile.ZipFile(path) as archive:
            container = ElementTree.fromstring(archive.read("META-INF/container.xml"))
            package_path = next(
                e.attrib["full-path"] for e in container.iter() if e.tag.endswith("rootfile")
            )
            package = ElementTree.fromstring(archive.read(package_path))
            manifest = {
                e.attrib["id"]: e.attrib.get("href", "")
                for e in package.iter()
                if e.tag.endswith("item")
            }
            for entry in package.iter():
                if not entry.tag.endswith("itemref"):
                    continue
                from posixpath import join, normpath

                name = normpath(
                    join(str(Path(package_path).parent), manifest[entry.attrib["idref"]])
                )
                parser = PlainText()
                parser.feed(archive.read(name).decode("utf-8-sig"))
                yield "EPUB section " + name, "".join(parser.parts)
    elif path.suffix.lower() in {".txt", ".md"}:
        for unit, text in enumerate(path.read_text(encoding="utf-8-sig").split("\f"), 1):
            yield f"Text section {unit}", text
    else:
        raise ValueError("Reference documents must be PDF, EPUB, TXT or Markdown")


def add_document(
    path: Path,
    source_id: str,
    catalogue: dict,
    extent: str = "preview",
    url: str = "",
    text_provenance: dict | None = None,
) -> dict:
    if source_id not in catalogue["sources"]:
        raise ValueError("Unknown reference source ID")
    if extent not in {"preview", "frontmatter", "full"}:
        raise ValueError("Reference extent must be preview, frontmatter or full")
    if text_provenance is not None and not isinstance(text_provenance, dict):
        raise ValueError("Reference text provenance must be a JSON object")
    provenance_json = json.dumps(text_provenance or {}, sort_keys=True, ensure_ascii=False)
    path = path.expanduser().resolve(strict=True)
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    identity = f"{source_id}\0{digest}\0{extent}\0{EXTRACTOR_VERSION}"
    if text_provenance:
        identity += "\0" + provenance_json
    document_id = hashlib.sha256(identity.encode()).hexdigest()
    root = library_path().parent
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    snapshot = root / (document_id + path.suffix.lower())
    if snapshot.exists():
        with snapshot.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError("Stored reference document has changed")
    if not snapshot.exists():
        shutil.copyfile(path, snapshot)
        os.chmod(snapshot, 0o600)
    units = list(document_units(snapshot))
    if not any(text.strip() for _, text in units):
        raise ValueError("No extractable reference text; the document may need OCR")
    with closing(sqlite3.connect(library_path())) as db, db:
        db.row_factory = sqlite3.Row
        db.executescript("""
        CREATE TABLE IF NOT EXISTS documents(id TEXT PRIMARY KEY,source_id TEXT,title TEXT,
          edition TEXT,extent TEXT,sha256 TEXT,path TEXT,url TEXT,units INTEGER,extractor TEXT);
        CREATE TABLE IF NOT EXISTS passages(id INTEGER PRIMARY KEY,document_id TEXT,
          locator TEXT,text TEXT,sha256 TEXT);
        CREATE VIRTUAL TABLE IF NOT EXISTS passage_search USING fts5(text, tokenize='unicode61');
        CREATE INDEX IF NOT EXISTS passage_document ON passages(document_id,id);
        """)
        if "extractor" not in {r[1] for r in db.execute("PRAGMA table_info(documents)")}:
            db.execute(
                "ALTER TABLE documents ADD COLUMN extractor TEXT DEFAULT 'legacy-unverified'"
            )
        if "text_provenance" not in {r[1] for r in db.execute("PRAGMA table_info(documents)")}:
            db.execute(
                "ALTER TABLE documents ADD COLUMN text_provenance TEXT NOT NULL DEFAULT '{}'"
            )
        ensure_search_index(db)
        existing = db.execute("SELECT * FROM documents WHERE id=?", (document_id,)).fetchone()
        if existing:
            return decode_document(existing)
        source = catalogue["sources"][source_id]
        db.execute(
            "INSERT INTO documents(id,source_id,title,edition,extent,sha256,path,url,units,extractor,text_provenance) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                document_id,
                source_id,
                source["title"],
                source["edition"],
                extent,
                digest,
                str(snapshot),
                url or source.get("url", ""),
                len(units),
                EXTRACTOR_VERSION,
                provenance_json,
            ),
        )
        for label, text in units:
            # Long EPUB/text sections are indexed in bounded units; source PDFs
            # keep exact PDF-page locators. A unit number is never a printed page.
            for start in range(0, max(len(text), 1), 6000):
                chunk = text[start : start + 6000]
                if not chunk.strip():
                    continue
                locator = label + (
                    f", characters {start}:{start + len(chunk)}" if len(text) > 6000 else ""
                )
                chunk_hash = hashlib.sha256(chunk.encode()).hexdigest()
                cursor = db.execute(
                    "INSERT INTO passages(document_id,locator,text,sha256) VALUES(?,?,?,?)",
                    (document_id, locator, chunk, chunk_hash),
                )
                db.execute(
                    "INSERT INTO passage_search(rowid,text) VALUES(?,?)",
                    (cursor.lastrowid, searchable_text(chunk)),
                )
        db.commit()
        os.chmod(library_path(), 0o600)
        return decode_document(
            db.execute("SELECT * FROM documents WHERE id=?", (document_id,)).fetchone()
        )


STOP_WORDS = set(
    "the and for that this with have from they their there should could would not but are was were will you your our she his her its who what where when how then than into about can does did has had these those some been being all more most one use used using".split()
)


def search(
    query: str,
    source_id: str | None = None,
    limit: int = 3,
    snapshot: list[dict] | None = None,
    max_chars: int = 1200,
) -> list[dict]:
    if not library_path().exists() or snapshot == []:
        return []
    terms = list(
        dict.fromkeys(
            word.lower()
            for word in re.findall(r"[^\W_]{3,}", searchable_text(query))
            if word.lower() not in STOP_WORDS
        )
    )[:32]
    if not terms:
        return []
    expression = " OR ".join('"' + word + '"' for word in terms)
    where, values = (
        ["passage_search MATCH ?", "d.extent!='frontmatter'", "d.extractor=?"],
        [expression, EXTRACTOR_VERSION],
    )
    if source_id:
        where.append("d.source_id=?")
        values.append(source_id)
    if snapshot is not None:
        ids = [document["id"] for document in snapshot]
        where.append("d.id IN (" + ",".join("?" for _ in ids) + ")")
        values.extend(ids)
    with closing(sqlite3.connect(library_path().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        provenance = (
            "d.text_provenance"
            if "text_provenance" in {r[1] for r in db.execute("PRAGMA table_info(documents)")}
            else "'{}'"
        )
        rows = db.execute(
            f"""SELECT p.id AS passage_id,p.document_id,p.locator,p.text,p.sha256 AS passage_sha256,
          d.source_id,d.title,d.edition,d.extent,d.url,{provenance} AS text_provenance FROM passage_search
          JOIN passages p ON p.id=passage_search.rowid JOIN documents d ON d.id=p.document_id WHERE """
            + " AND ".join(where)
            + " ORDER BY bm25(passage_search),p.id LIMIT ?",
            values + [max(1, min(limit, 10))],
        ).fetchall()
    result = []
    for row in rows:
        passage = dict(row)
        passage["text_provenance"] = json.loads(passage["text_provenance"] or "{}")
        text = passage.pop("text")
        hits = matching_positions(text, terms)
        start = max(0, (min(hits) if hits else 0) - 150)
        end = min(len(text), start + max(200, min(max_chars, 2400)))
        passage.update(excerpt_start=start, excerpt_end=end, text=text[start:end])
        result.append(passage)
    return result


def materialize(metadata: list[dict]) -> list[dict]:
    if not metadata:
        return []
    with closing(sqlite3.connect(library_path().as_uri() + "?mode=ro", uri=True)) as db:
        results = []
        for item in metadata:
            row = db.execute(
                "SELECT text,sha256 FROM passages WHERE id=? AND document_id=?",
                (item["passage_id"], item["document_id"]),
            ).fetchone()
            if (
                not row
                or row[1] != item["passage_sha256"]
                or hashlib.sha256(row[0].encode()).hexdigest() != row[1]
            ):
                raise ValueError("Reference passage is missing or changed")
            results.append(dict(item, text=row[0][item["excerpt_start"] : item["excerpt_end"]]))
        return results
