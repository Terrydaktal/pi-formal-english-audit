"""Obtain the publicly offered samples; never treats a sample as a full edition."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx

from formal_english_audit.config import Settings, data_root, load_assets
from formal_english_audit.source_library import add_document


def main():
    os.umask(0o077)
    catalogue = load_assets(Settings())["references"]
    root = data_root() / "references" / "downloads"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    results = []
    for source_id in ("CGEL_2002", "CGEU_2004", "NHR_2014"):
        source = catalogue["sources"][source_id]
        for field, extent in (("preview_url", "preview"), ("frontmatter_url", "frontmatter")):
            url = source.get(field)
            if not url:
                continue
            path = root / f"{source_id}-{extent}.pdf"
            if not path.exists():
                with httpx.stream("GET", url, follow_redirects=True, timeout=60) as response:
                    response.raise_for_status()
                    if urlsplit(str(response.url)).hostname not in {
                        "assets.cambridge.org",
                        "api.pageplace.de",
                    }:
                        raise ValueError("Unexpected sample download host")
                    partial = path.with_suffix(".pdf.part")
                    try:
                        with partial.open("xb") as stream:
                            size = 0
                            for chunk in response.iter_bytes():
                                size += len(chunk)
                                if size > 50_000_000:
                                    raise ValueError("Sample exceeds 50 MB download limit")
                                stream.write(chunk)
                        if not partial.read_bytes().startswith(b"%PDF-"):
                            raise ValueError("Expected a PDF sample")
                        os.replace(partial, path)
                    finally:
                        partial.unlink(missing_ok=True)
            if not path.read_bytes().startswith(b"%PDF-"):
                raise ValueError("Existing sample path does not contain a PDF")
            document = add_document(path, source_id, catalogue, extent, url)
            results.append(
                {
                    "source_id": source_id,
                    "extent": extent,
                    "url": url,
                    "sha256": document["sha256"],
                    "document_id": document["id"],
                    "units": document["units"],
                    "path": str(path),
                }
            )
    receipt = {
        "acquired_at": datetime.now(timezone.utc).isoformat(),
        "documents": results,
        "full_editions_acquired": False,
        "scope": "Only publicly offered samples and frontmatter.",
    }
    (root / "acquisition.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    main()
