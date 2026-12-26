"""Synthetic CLI inputs and explicit review decisions, never for use as real evidence."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
from unittest.mock import patch

from litsearch import cli
from litsearch.core import classify_and_score
from litsearch.evidence import _REVIEW_CONTEXT_FIELDS, build_evidence_cards, review_template
from litsearch.models import Record
from litsearch.outputs import write_records_json
from litsearch.topics import keyword_topic


def save(path: Path, value) -> Path:
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path


def read(path: Path):
    return json.loads(path.read_bytes())


def fixture(root: Path, *, role="primary", reverse=False, claim="合成测试使用了独立验证集。",
            title="Machine learning validation example", doi="10.1234/synthetic-validation",
            approved=True, subject="machine learning", misstate_value=False) -> Path:
    """Exercise the real CLI. Do not use a live service, cache or personal review."""
    root.mkdir()
    source, review = root / "records.json", root / "decision.json"
    topic = keyword_topic([subject])
    included = Record(title=title, doi=doi, year="2025", authors=["Example, A."],
                      abstract="Machine learning validation used an independent test set. "
                               "The synthetic test achieved an accuracy of 82.1% on the test set.")
    pending = Record(title="Machine learning pending sample", doi="10.1234/synthetic-pending",
                     abstract="Machine learning validation used another synthetic test set.")
    write_records_json(source, [included, pending])

    def verify(row, _store):
        row.identity_status = "verified"
        row.verified_abstract = row.abstract
        return []

    verify(included, None)
    classify_and_score(included, topic)
    build_evidence_cards(included, topic)
    first, second = [card["id"] for card in included.evidence]
    payload = review_template([included], topic)
    context = dict.fromkeys(_REVIEW_CONTEXT_FIELDS, "not_applicable")
    # The underlying quotation stays at 82.1% even for a mistaken decision.
    value = "92.1" if misstate_value else "82.1"
    context.update(metric="other", value=value, unit="%", limitations="not_reported")
    claims = [{"kind": "qualitative", "text": claim, "evidence_ids": [first]},
              {"kind": "quantitative", "text": f"合成测试的准确率为 {value}%。", "context": context, "evidence_ids": [second]}]
    payload["decisions"][0].update(decision="include" if approved else "exclude", reviewer="Test reviewer",
                                   reason="Synthetic fixture only", claims=claims[::-1] if reverse else claims, role=role)
    save(review, payload)
    parser = cli.build_parser()
    out = root / "run"
    args = parser.parse_args(["--keyword", subject, "--from-json", str(source), "--review-decisions", str(review),
                              "--pdf-dir", str(root / "pdfs"), "--cache-dir", str(root / "cache"),
                              "--skip-pdf-extraction", "--out-dir", str(out)])
    cli._validate_args(parser, args)
    with patch("litsearch.cli.verify_record", side_effect=verify), contextlib.redirect_stdout(io.StringIO()):
        counts = cli.run(args)
    if counts["review_ready"] != int(approved and not misstate_value):
        raise AssertionError((out / "review_claim_checks.csv").read_text(encoding="utf-8-sig"))
    return out


def outline(*ids):
    return {"schema_version": 1, "title": "机器学习验证方法", "points": [
        {"id": "design", "section": "实验设计", "question": "如何划分验证集？", "terms": ["machine learning"],
         "claims": list(ids[:1])},
        {"id": "results", "section": "结果", "question": "测试集表现如何？", "terms": ["machine learning", "validation"],
         "quantitative": True, "role": "primary", "claims": list(ids[1:])},
    ]}
