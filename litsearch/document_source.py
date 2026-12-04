"""Extract selected pages or JATS body text from an explicit remote document."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from typing import Any
from xml.etree.ElementTree import Element, TreeBuilder
from xml.parsers import expat

from .core import norm_doi
from .document_parse import DocumentBytes, Options, parse_bounded
from .net import HttpClient, NetworkError, redact_url


MAX_INPUT_BYTES = 20_000_000


def _xml_element(raw: bytes) -> Element:
    builder = TreeBuilder()
    parser = expat.ParserCreate()
    depth = 0

    def start(tag: str, attributes: dict[str, str]) -> None:
        nonlocal depth
        depth += 1
        if depth > 64:
            raise ValueError("JATS nesting exceeds the XML depth limit")
        builder.start(tag, attributes)

    def end(tag: str) -> None:
        nonlocal depth
        builder.end(tag)
        depth -= 1

    def doctype(_name: str, _system_id: str, _public_id: str, has_internal_subset: int) -> None:
        if has_internal_subset:
            raise ValueError("JATS internal DTD subsets are unsupported")

    def skipped_entity(name: str, _parameter: int) -> None:
        raise ValueError(f"Unresolved JATS XML entity: {name}")

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = builder.data
    parser.StartDoctypeDeclHandler = doctype
    parser.ExternalEntityRefHandler = lambda *_: 0
    parser.SkippedEntityHandler = skipped_entity
    parser.Parse(raw, True)
    return builder.close()


def _jats_body(raw: bytes, doi: str) -> dict[str, Any]:
    article = _xml_element(raw)
    if article.tag == "pmc-articleset":
        articles = article.findall("article")
        if len(articles) == 1:
            article = articles[0]
    if article.tag != "article":
        raise ValueError("Expected a single JATS article")
    identifiers = article.findall("./front/article-meta/article-id[@pub-id-type='doi']")
    if {norm_doi(item.text) for item in identifiers} != {doi}:
        raise ValueError("JATS front-matter DOI does not match the requested DOI")
    body = article.find("body")
    if body is None:
        raise ValueError("JATS response has no article body")

    blocks: list[dict[str, Any]] = []

    def visit(element: Element, anchor: str, parent_text: list[str] | None = None) -> None:
        if len(anchor) > 4096:
            raise ValueError("JATS body anchor exceeds the length limit")
        if element.tag in {"fig", "table-wrap"}:
            caption = element.find("caption")
            block = {"anchor": anchor, "id": element.get("id"), "kind": element.tag,
                     "text": " ".join("".join(caption.itertext()).split()) if caption is not None else ""}
            if element.tag == "table-wrap":
                block["table_visual_check_required"] = True
            blocks.append(block)
            if parent_text is not None:
                parent_text.append(" ")
            return

        block = None
        text = parent_text
        if element.tag in {"p", "title"}:
            block = {"anchor": anchor, "id": element.get("id"), "kind": element.tag, "text": ""}
            blocks.append(block)
            if parent_text is not None:
                parent_text.append(" ")
            text = []
        if text is not None and element.text:
            text.append(element.text)
        for index, child in enumerate(element, 1):
            visit(child, f"{anchor}/{child.tag}[{index}]", text)
            if text is not None and child.tail:
                text.append(child.tail)
        if block is not None:
            block["text"] = " ".join("".join(text).split())

    visit(body, "body")
    if not any(block["kind"] == "p" and block["text"] for block in blocks):
        raise ValueError("JATS body has no extractable paragraphs")
    return {"status": "extracted_pending_review", "blocks": blocks}


def _pdf_pages(raw: bytes, pages: str, ocr: str, tesseract: str, language: str) -> dict[str, Any]:
    report = parse_bounded(
        DocumentBytes(raw, ".pdf"),
        Options(pages=pages, ocr=ocr, tesseract=tesseract, language=language,
                max_pages=30, max_seconds=90, max_input_bytes=MAX_INPUT_BYTES),
    )
    return {
        "status": report["status"],
        "total_pages": report["total_pages"],
        "pages": [
            {
                "page": page["page"],
                "status": page["status"],
                "text": (page["native"] or {}).get("text", ""),
                "ocr": {
                    key: page["ocr"].get(key) for key in ("text", "quality", "mean_word_confidence")
                } if page["ocr"] else None,
                "errors": page["errors"],
            }
            for page in report["pages"]
        ],
        "table_candidates": [
            {key: table.get(key) for key in
             ("id", "page", "method", "bbox", "status", "caption", "notes", "raw_matrix", "grid", "cells")}
            for table in report["tables"]
        ],
    }


def read_source(
    url: str, doi: str, *, pages: str = "", ocr: str = "off",
    tesseract: str = "tesseract", language: str = "eng",
) -> dict[str, Any]:
    """Return extracted evidence candidates with provenance and no source file."""
    doi = norm_doi(doi)
    if not doi:
        raise ValueError("A valid DOI is required")
    response = HttpClient(email="", retries=0).request(
        url, timeout=20, max_bytes=MAX_INPUT_BYTES, accept="application/xml,text/xml,application/pdf",
    )
    retrieved_at = datetime.now(timezone.utc)
    raw = response.body
    if raw.startswith(b"%PDF-"):
        if not pages.strip():
            raise ValueError("Specify a PDF page range with --pages (up to 30 pages)")
        parsed = _pdf_pages(raw, pages, ocr, tesseract, language)
        method, identity = "pdf", "verify_title_and_doi_against_first_page"
    else:
        parsed = _jats_body(raw, doi)
        method, identity = "jats", "matched_front_matter_doi"
    return {
        "doi": doi,
        "url": redact_url(response.final_url),
        "retrieved_at_utc": retrieved_at.isoformat(),
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "source_bytes": len(raw),
        "method": method,
        "identity": identity,
        **parsed,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="Direct public PDF or JATS XML URL")
    parser.add_argument("--doi", required=True, help="DOI expected from the source")
    parser.add_argument("--pages", default="", help="PDF pages, e.g. 1,3-5 (required for PDF)")
    parser.add_argument("--ocr", choices=("off", "auto", "always"), default="off")
    parser.add_argument("--tesseract", default="tesseract", help="Tesseract executable")
    parser.add_argument("--language", default="eng", help="Tesseract language code")
    args = parser.parse_args(argv)
    try:
        report = read_source(
            args.url, args.doi, pages=args.pages, ocr=args.ocr,
            tesseract=args.tesseract, language=args.language,
        )
    except (NetworkError, OSError, ValueError, expat.ExpatError) as exc:
        print(f"Remote document extraction failed: {exc}", file=sys.stderr)
        return 2
    json.dump(report, sys.stdout, separators=(",", ":"))
    print()
    return 3 if report["status"] == "partial" else 0


if __name__ == "__main__":
    raise SystemExit(main())
