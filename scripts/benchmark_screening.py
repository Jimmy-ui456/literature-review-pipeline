"""Reproduce the six-review offline study in docs/SCREENING_VALIDATION.md. No downloads."""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from zipfile import ZipFile

from litsearch.core import classify_and_score, keyword_hits, passes_final_scope
from litsearch.models import Record
from litsearch.screening_benchmark import _metrics
from litsearch.topics import keyword_topic

DATASET = "https://doi.org/10.34894/DDCVCV"


@dataclass(frozen=True)
class File:
    file_id: int
    size: int
    digest: str

    def read(self, root: Path, key: str, name: str) -> bytes:
        path = root / key / name
        if not path.exists():
            path = root / (str(self.file_id) + path.suffix)
        # Bind both input files before parsing. Do not unpack the archive to disk.
        with path.open("rb") as handle:
            data = handle.read(self.size + 1)
        if len(data) != self.size or hashlib.sha256(data).hexdigest() != self.digest:
            raise ValueError(f"{key}/{name} 与指定的 SYNERGY+ 4.0 文件不符")
        return data


@dataclass(frozen=True)
class Study:
    key: str
    phase: str
    doi: str
    terms: tuple[str, ...]
    focus: tuple[str, ...]
    labels: File
    works: File


# Fixed before screening. The first term in each tuple is the single-phrase baseline.
STUDIES = (
    Study("Abgaz_2023", "pilot", "https://doi.org/10.1109/tse.2023.3287297",
          ("microservices", "microservice", "micro-services", "micro-service",),
          ("monolith", "monoliths", "monolithic", "decomposition", "decompose", "decomposing",
           "decomposed", "migration", "migrating", "extraction", "identification",),
          File(670330, 65169, "5821b3dfb0194544e76e63c4b3f7d945999fa6f98f20b041b65dd0962b04830d"),
          File(670148, 1510474, "1bdda40c6668cb36f68880f6a5f4bff0f34cd9c7513e70f500edaaf88276f7c3")),
    Study("Cinquin_2018", "pilot", "https://doi.org/10.1016/j.compedu.2018.12.004",
          ("e-learning", "online learning", "online education", "elearning", "distance learning",
           "digital learning", "e learning", "web based learning", "web based education",
           "distance education",),
          ("cognitive", "disability", "disabilities", "impairment", "impairments", "dyslexia",
           "dyslexic", "intellectual", "autism", "accessible", "accessibility",),
          File(670328, 74213, "9d9a330cc059dfee3deb70ac86a87350161ae80e33e40df53364b66e7e09ce13"),
          File(670438, 2413058, "b621a2b36cc23e0a0155b3386d18c162eb4011bdd619abd4742370465efec0da")),
    Study("Kapuka_2021", "pilot", "https://doi.org/10.1002/ecs2.3860",
          ("climate change", "climatic change", "climate variability", "climate changes",
           "changing climate", "global warming", "climate impacts", "climatic changes",),
          ("species", "habitat", "habitats", "ecosystem", "ecosystems", "vegetation", "biodiversity",
           "population", "populations", "ecological", "adaptation", "adaptations", "conservation",
           "wildlife",),
          File(670557, 39522, "016128fc71dcd2151b74c17a63ee4ff122970cadc1a828818ccde7b449658b18"),
          File(670535, 1321219, "495a2c9358c3f575520e6ac985f4a40efb85d1e9ca6d0f35e26ac8bb11bd153b")),
    Study("Chueca_2023", "reserved", "https://doi.org/10.1016/j.infsof.2023.107330",
          ("game development", "game software", "video games", "video game", "computer game",
           "computer games", "digital games", "digital game", "game industry", "games development",
           "game developers", "videogames",),
          ("software", "development", "engineering", "architecture", "production", "tools",
           "developer", "developers", "requirements", "testing", "design", "programming",),
          File(670420, 223715, "e35c41b92e2484c107238d99c99f6da91643a1881818210116e56a5dfe8ef7ad"),
          File(670313, 5462873, "6f5ee2664e059b7270a8dcda2d1e6f2ed34da562079b5a1da96d80828a65fcc4")),
    Study("Mejean_2024", "reserved", "https://doi.org/10.1088/1748-9326/ad376e",
          ("climate change", "global warming", "climatic change", "climate impacts",
           "climate variability", "climate shocks", "climate changes", "changing climate",
           "climatic changes",),
          ("income", "distribution", "distributional", "inequality", "inequalities", "poverty",
           "poor", "disparities", "equity", "welfare", "inequity", "disadvantaged", "wealth",
           "economics",),
          File(670531, 81508, "7c60c51be61584bc1a6b971a39bfed04697a2347d4d32f4d42a012ff5200ed67"),
          File(670395, 3202980, "fbb7acb6e3c500e76e7517721ee30c6579ab389c9e4190552e85d7165dca27d7")),
    Study("Xu_2022", "reserved", "https://doi.org/10.1016/j.edurev.2022.100474",
          ("international students", "international student", "overseas students",
           "overseas student", "international higher education", "foreign students",
           "foreign student", "study abroad", "studying abroad",),
          ("learning", "needs", "experience", "experiences", "satisfaction", "expectations",
           "motivation", "motivations", "adjustment", "academic", "teaching", "classroom", "support",
           "environment",),
          File(670615, 241192, "c76dad22f52439ced8db7131fad33b580f3fbdbb604d235f5bc36e0d414360b8"),
          File(670350, 6726201, "a5e00252841a5080f3ef7406a7bf136130290c2d04b0b501b6644fc5113bdca3")),
)


def _abstract(work: dict) -> str:
    index = work.get("abstract_inverted_index_cleaned")
    if not index or work["open_access"]["is_oa"] is not True:
        return ""
    words = sorted((position, word) for word, positions in index.items() for position in positions)
    if any(position != i for i, (position, _) in enumerate(words)):
        raise ValueError("摘要词序缺失或重复")
    text = " ".join(word for _, word in words).strip()
    return text if len(words) >= 20 or len(text) >= 100 else ""


def _joined(labels: bytes, works: bytes):
    remaining = {}
    for row in csv.DictReader(io.StringIO(labels.decode("utf-8-sig"), newline="")):
        key = row["openalex_id"].lower()
        values = row["label_abstract_included"], row["label_included"]
        if (key in remaining or not re.fullmatch(r"https://openalex.org/w[0-9]+", key)
                or any(v not in ("0", "1") for v in values)):
            raise ValueError("标签文件的标识符重复、编号或标签无效")
        remaining[key] = (values[0] == "1", values[1] == "1")
    with ZipFile(io.BytesIO(works)) as archive:
        for member in archive.infolist():
            for work in json.loads(archive.read(member)):
                label = remaining.pop(work["id"].lower(), None)
                if label is None:
                    raise ValueError("书目标识符重复或没有对应的标签")
                yield (work["title"] or "").strip(), _abstract(work), *label
    for label in remaining.values():
        yield "", "", *label


def _predict(topic, title: str, text: str) -> bool:
    record = Record(title, abstract=text)
    classify_and_score(record, topic)
    return passes_final_scope(record)


def _measure(study: Study, rows):
    primary, expanded = keyword_topic([study.terms[0]]), keyword_topic(list(study.terms))
    counts = defaultdict(Counter)
    missing = Counter()
    for title, abstract, keep, final in rows:
        if not title:
            missing.update(total=1, screening_positive=int(keep), final_positive=int(final))
            continue
        for text, scopes in (("", ["titles"]), (abstract, ["available"])):
            if abstract:
                scopes.append("paired_with_abstract" if text else "paired_title_only")
            one = _predict(primary, title, text)
            many = _predict(expanded, title, text)
            hit = bool(keyword_hits(study.focus, title, text))
            for name, prediction in (("primary", one), ("expanded", many), ("both", many and hit),
                                     ("either", many or hit)):
                for scope in scopes:
                    for step, truth in (("screening", keep), ("final", final)):
                        verdict = ("tp" if truth else "fp") if prediction else ("fn" if truth else "tn")
                        counts[(step, scope, name)][verdict] += 1
    return counts, missing


def _pool(parts) -> dict:
    totals = defaultdict(Counter)
    missing = Counter()
    for counts, absent in parts:
        missing.update(absent)
        for key, values in counts.items():
            totals[key].update(values)
    summary = {"unmatched_or_untitled": dict(missing)}
    for (step, scope, name), counts in sorted(totals.items()):
        scores = _metrics(counts)
        summary.setdefault(step, {}).setdefault(scope, {})[name] = {
            k: scores[k] for k in ("total", "tp", "fp", "fn", "tn", "precision", "recall", "accuracy")
        }
    return summary


def benchmark(root: Path) -> dict:
    results = {}
    for study in STUDIES:
        labels = study.labels.read(root, study.key, "labels.csv")
        works = study.works.read(root, study.key, "works_1.zip")
        results[study] = _measure(study, _joined(labels, works))
    return {
        "schema_version": 1, "scope": "offline_screening_only", "dataset": DATASET, "version": "4.0",
        "studies": {study.key: {"doi": study.doi, "phase": study.phase, "terms": study.terms,
                                "focus": study.focus, "scores": _pool([result])}
                    for study, result in results.items()},
        "phases": {phase: _pool(r for s, r in results.items() if s.phase == phase)
                   for phase in ("pilot", "reserved")},
        "pooled": _pool(results.values()),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="用本机 SYNERGY+ 4.0 的六组书目和原始标签复测初筛。仅输出汇总。")
    parser.add_argument("--data-dir", type=Path, required=True, help="六个课题子目录所在的文件夹")
    parser.add_argument("--output", type=Path, required=True, help="新建汇总 JSON")
    args = parser.parse_args(argv)
    try:
        if args.output.exists():
            raise FileExistsError("输出文件已经存在，请指定新文件")
        results = benchmark(args.data_dir)
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(results, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
    except (OSError, ValueError) as exc:
        print(f"未完成。{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
