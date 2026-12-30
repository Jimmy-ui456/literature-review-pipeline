"""Offline union of independent keyword captures. Recompute identities before screening."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from . import discovery, discovery_bridge, public_search
from .core import merge_records, norm_doi
from .models import Record, SOURCE_QUARANTINE
from .outputs import _write_csv
from .topics import KeywordTopic, keyword_topic

MAX_BATCHES = 6


def _held_reasons(provenance: dict) -> dict[str, str]:
    """Index holds by DOI without treating a withheld variant as a usable source."""
    from .review_queue import CONFLICT_FIELDS, index_notice_ids

    notices = index_notice_ids(provenance)
    held = {}
    for entry in provenance["candidates"]:
        if not entry["withheld"]:
            continue
        fields = entry["conflicts"] | entry["computed_conflicts"]
        labels = [v for k, v in CONFLICT_FIELDS.items() if k in fields]
        if "author_count" in fields:
            labels.append("作者条目数")
        if entry["candidate_id"] in notices:
            reason = "可能有撤稿或更正，先核对出版方通知"
        elif entry.get("withheld_unresolved_id_or_notice"):
            reason = "标识符或更新通知待核对"
        elif entry.get("previously_withheld"):
            reason = "原批次暂扣，查" + "、".join(labels) if labels else "原批次已有未解决的冲突"
        else:
            reason = "来源不一致，请核对" + ("、".join(labels) or "题录与版本")
        for key in entry["identifiers"]:
            if key.startswith("doi:"):
                held[key[4:]] = reason
    return held


@dataclass
class Collection:
    topic: KeywordTopic
    records: list[Record]
    provenance: dict
    parts: list[dict]
    original: list[set[str]]
    first_seen: dict[str, tuple[str, str]]

    def describe(self, manifest: dict) -> None:
        queries = defaultdict(list)
        for plan in self.provenance["plans"]:
            for key in plan["sources"]:
                column = "queries" if key == "europepmc" else key + "_queries"
                queries[key].extend(plan[column])
        manifest["arguments"]["sources"] = []
        manifest["queries"] = dict(queries)
        manifest["input"] = {"kind": "combined_captures", "batches": self.parts,
                             "sha256": self.provenance["source_sha256"],
                             "counts": self.provenance["counts"], "status": self.provenance["input_status"]}
        if "dblp" in queries:
            from .dblp_keyword import CREDIT as DBLP_CREDIT
            manifest["input"]["dblp_attribution"] = DBLP_CREDIT
        if "doaj" in queries:
            from .doaj_keyword import CREDIT
            manifest["input"]["doaj_attribution"] = CREDIT
        if "openaire" in queries:
            from .openaire_keyword import CREDIT
            manifest["input"]["openaire_attribution"] = CREDIT

    def report(self, directory: Path, candidates: list[Record]) -> dict:
        union = set().union(*self.original)
        dois = [norm_doi(r.doi) for r in candidates]
        current = set(dois)
        current.discard("")
        missing = union - current
        reasons = _held_reasons(self.provenance) if missing else {}

        def rows():
            links = {v["source_id"]: v["observation"]["batch"] for v in self.provenance["observations"]}
            for n, (r, doi) in enumerate(zip(candidates, dois, strict=True), 1):
                sources = sorted({links[s] for s in r.source_ids if s in links})
                state = ("无 DOI" if not doi else "首批已入选" if doi in self.original[0] else
                         "后续批次补入" if doi in union else "合并后新命中")
                yield {"合并序号": n, "变化": state, "原始批次": " / ".join(map(str, sources)),
                       "DOI": doi, "题名": r.title, "年份": r.year}
            batches = [(str(i), ds) for i, ds in enumerate(self.original, 1)]
            for doi in sorted(missing):
                title, year = self.first_seen[doi]
                parts = [number for number, ds in batches if doi in ds]
                yield {"合并序号": "", "变化": "合并后未入选", "原始批次": " / ".join(parts),
                       "DOI": doi, "题名": title, "年份": year,
                       "核对原因": reasons.get(doi, "请按 DOI 核对合并后的筛选结果与更新提示"),
                       "核对文件": "import_issues.csv" if doi in reasons else "screening_decisions.csv"}

        name = "batch_changes.csv"
        _write_csv(directory / name, rows(), ["合并序号", "变化", "原始批次", "DOI", "题名", "年份", "核对原因", "核对文件"])
        return {"file": name, "first": len(self.original[0]), "before": len(union), "distinct": len(current),
                "added": len(current - self.original[0]), "lost_first": len(self.original[0] - current),
                "removed": len(missing), "withheld": len(missing & reasons.keys()),
                "new_after_screening": len(current - union),
                "overlap": sum(map(len, self.original)) - len(union)}


def load(folders: list[str]) -> Collection:
    """Trust only replayed provider data, not prior approvals, HTML, CSV or converted records."""
    from .cli import screening_lists
    from .local_spellings import expand

    if not 2 <= len(folders) <= MAX_BATCHES:
        raise ValueError("请选择 2 至 6 份同课题的原始公开检索结果。")
    groups = discovery.CandidateGroups()
    plans, parts, original, terms, audits, unresolved = [], [], [], [], [], []
    frozen, seen = set(), set()
    first_seen = {}
    observations = 0
    for n, folder in enumerate(folders, 1):
        inspected = public_search.inspect_capture(Path(folder))
        search = inspected.search
        capture = search.capture
        if (capture in seen or not capture or
                any(p["responses_sha256"] == search.index_hash for p in parts)):
            raise ValueError("原始检索或响应完全相同，请换一份结果。")
        seen.add(capture)
        plan = search.plan()
        observations += plan["budgets"]["records"]
        if observations > 5000:
            raise ValueError("合并后的原始检索预算超过 5000 条，请减少批数。")
        runner, replay = inspected.replay()
        del inspected
        if (set(runner.replay) | runner.replay_failures != {r["url"] for r in runner.requests}
                or public_search.from_folder(capture) != search):
            raise ValueError("检索响应缺失或已改变，请核对原目录。")
        raw, info = discovery_bridge.convert_replay(replay)
        topic = keyword_topic(list(search.terms))
        if search.local_terms:
            topic = expand(topic, search.local_terms)
        terms.extend([*search.terms, *search.local_terms])
        merged = merge_records((r for r in raw if SOURCE_QUARANTINE not in r.processing_warnings),
                               topic, shared_titles={})
        retained, _ = screening_lists(merged)
        ids = set()
        for record in retained:
            if doi := norm_doi(record.doi):
                ids.add(doi)
                first_seen.setdefault(doi, (record.title, record.year))
        original.append(ids)
        plans.append(plan)
        parts.append({"number": n, "folder": capture.parent.name, "terms": list(search.terms),
                      "local_terms": list(search.local_terms), "sources": list(search.sources),
                      "plan_sha256": discovery.plan_digest(plan), "responses_sha256": search.index_hash,
                      "doi": len(ids), "status": replay["status"], "errors": len(replay["errors"])})
        for c in info["candidates"]:
            if c["withheld"]:
                frozen.update(c["identifiers"])
        for c in replay["candidates"]:
            for obs in c["observations"]:
                groups.register(c["identifiers"], {**obs, "batch": n})
        unresolved.extend({**u, "batch": n} for u in replay["unresolved_references"])
        audits.extend({**a, "batch": n} for a in replay["coverage"])
    combined = keyword_topic(list(dict.fromkeys(terms)))
    groups.finalize()
    data = {"schema_version": 2, "topic_fingerprint": combined.fingerprint,
            "status": "partial" if any(p["status"] == "partial" for p in parts) else "bounded_retrieval_finished",
            "batches": parts, "candidates": groups.candidates, "unresolved_references": unresolved, "coverage": audits}
    records, provenance = discovery_bridge.convert_replay(data, held_ids=frozen)
    provenance["plans"] = plans
    return Collection(combined, records, provenance, parts, original, first_seen)


def run(folders: tuple[Path, ...], parent: Path) -> public_search.Result:
    """Create a folder that existing reading and review tools can consume without a synthetic search plan."""
    from . import cli
    from .library_actions import _output_parent, _destination

    parent = _output_parent(str(parent))
    if any(discovery_bridge._redirected(p) for p in (*parent.parents, parent)):
        raise ValueError("请选择不含符号链接或联接点的保存位置。")
    prepared = load([str(f) for f in folders])
    for folder in folders:
        source = folder.parent if folder.name in {"capture", "screen"} else folder
        if parent.resolve().is_relative_to(source.resolve()):
            raise ValueError("请在原检索目录外选择保存位置。")
    directory = _destination(str(parent), "combined")
    screen = directory / "screen"
    parser = cli.build_parser()
    args = parser.parse_args([f"--out-dir={screen}", f"--pdf-dir={directory / 'pdfs'}",
                              f"--cache-dir={directory / 'cache'}", "--skip-download", "--skip-pdf-extraction",
                              "--email", "", "--ncbi-api-key", "", "--openalex-api-key", ""])
    cli._validate_args(parser, args)
    summary = cli.run(args, collection=prepared)
    diff = summary["batch_changes"]
    issue = sum(bool(p["errors"]) for p in prepared.parts)
    message = (f"本机合并 {len(folders)} 批，留下 {diff['distinct']} 个不同 DOI。"
               f"比第一批补入 {diff['added']} 个，移出 {diff['lost_first']} 个。")
    if issue:
        message += f"其中 {issue} 批有查询缺口，请回原目录核对。"
    return public_search.Result(directory, screen / summary["overview_file"], message,
                                len(folders) - issue, len(folders), 0, 0, summary["retained"])
