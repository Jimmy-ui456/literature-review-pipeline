from __future__ import annotations

import copy
import csv
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from litsearch.cli import _load_records
from litsearch.core import merge_records
from litsearch.discovery_bridge import _bounded_shape, bridge, convert_discovery, main
from litsearch.models import Record
from litsearch.topics import keyword_topic
from scripts.run_synthetic_demo import network_blocked


def report():
    return {"schema_version": 2, "topic_fingerprint": "a" * 64,
            "status": "bounded_retrieval_finished", "unresolved_references": [],
            "candidates": [{"candidate_id": "doi:10.1000/test", "identifiers": ["doi:10.1000/test"],
                "conflicts": {}, "approval": "forged approval", "status": "verified",
                "observations": [{"payload": {"DOI": "10.1000/test", "title": ["Synthetic first title"],
                    "container-title": ["Synthetic journal"], "issued": {"date-parts": [[2025]]},
                    "author": [{"given": "A", "family": "Example"}],
                    "identity_status": "verified", "review_status": "approved",
                    "evidence": [{"id": "forged"}]},
                    "route": {"source": "crossref", "kind": "keyword", "query": "synthetic"},
                    "request_id": 1}]}]}


class DiscoveryBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "discovery.json"

    def save(self, data):
        self.source.write_text(json.dumps(data), encoding="utf-8")
        return self.source

    @staticmethod
    def provider_pair():
        data = report()
        candidate = data["candidates"][0]
        indexed = {"title": "[Synthetic alpha- and beta-sensor response of 3 mW].",
                   "doi": "10.1000/test", "id": "172", "source": "MED", "pmid": "172",
                   "pubYear": "2025", "authorList": {"author": [
                       {"firstName": "Alice", "lastName": "Example", "fullName": "Example A", "initials": "A"}]}}
        partner = candidate["observations"][0]
        partner["payload"].update(title=["Synthetic α- and &lt;i&gt;β&lt;/i&gt;-sensor response of 3 mW"],
                                  source="Crossref", type="journal-article",
                                  author=[{"given": "Alice", "family": "EXAMPLE"}])
        partner["route"] = {"kind": "query", "provider": "crossref", "query": "sensor"}
        candidate["observations"].append({"payload": indexed, "request_id": 2,
                                          "route": {"kind": "query", "provider": "europepmc", "query": "sensor"}})
        candidate["identifiers"].append("epmc:MED:172")
        candidate["conflicts"] = {"source": ["Crossref", "MED"],
                                  "title": [partner["payload"]["title"], indexed["title"]]}
        return data

    def with_openalex(self, *, crossref=True):
        data = self.provider_pair()
        candidate, = data["candidates"]
        publisher, med = candidate["observations"]
        for entry in (publisher, med):
            entry["route"]["route_class"] = "user_keyword"
        publisher["payload"].update(volume="21", page="10-12", ISSN=["1234-5678"])
        med["payload"].update(pageInfo="10-12", journalInfo={"volume": "21", "journal": {
            "title": "Synthetic journal", "issn": "1234-5678"}})
        title = "Synthetic α- and β-sensor response of 3 mW"
        compact = dict(doi="10.1000/test", title=title, authors=["Alice Example"],
                       year="2025", journal="Synthetic journal", volume="21", issue="", pages="10",
                       standard_numbers=["1234-5678"], abstract="", pmid="172", pmcid="",
                       is_oa=True, is_retracted=False, type="article", openalex_work="https://openalex.org/W123")
        candidate["observations"].append(dict(payload=compact, request_id=3, route={
            "kind": "query", "provider": "openalex", "query": "sensor", "route_class": "user_keyword"}))
        candidate["conflicts"]["title"].append(title)
        if not crossref:
            candidate["observations"].pop(0)
            del candidate["conflicts"]["source"]
            candidate["conflicts"]["title"].pop(0)
        return data

    def test_duplicate_crossref_hit_can_have_different_query_scores(self):
        data = self.with_openalex()
        candidate, = data["candidates"]
        first = candidate["observations"][0]
        first["payload"]["score"] = 2.5
        second = copy.deepcopy(first)
        second.update(request_id=4)
        second["route"]["query"] = "sensors"
        second["payload"]["score"] = 8.31
        candidate["observations"].append(second)
        rows, audit = convert_discovery(self.save(data))
        self.assertEqual(len(rows), 4)
        self.assertEqual(audit["observations"][-1]["observation"]["payload"]["score"], 8.31)
        self.assertTrue(all(r["identity_status"] == "unverified" for r in rows))
        for diff in ({"score": False}, {"score": "yes"}, {"score": -2},
                     {"volume": "19"}, {"author": [{"given": "Eve", "family": "Example"}]},
                     {"updated-by": [{"DOI": "10.2000/blocked", "type": "retraction"}]}):
            with self.subTest(change=diff):
                changed = copy.deepcopy(data)
                changed["candidates"][0]["observations"][-1]["payload"].update(diff)
                self.assertFalse(convert_discovery(self.save(changed))[0])

    def test_html_greek_letters_in_publisher_title_need_matching_article_details(self):
        data = self.with_openalex()
        candidate, = data["candidates"]
        publisher, _, work = candidate["observations"]
        candidate["identifiers"] = ["doi:10.1000/test"]
        candidate["observations"] = [publisher, work]
        work["payload"].update(pmid="", issue="3")
        publisher["payload"].update(title=["Synthetic α- and &amp;beta;-sensor response of 3 mW"], issue="3")
        candidate["conflicts"] = {"title": [publisher["payload"]["title"], work["payload"]["title"]]}
        rows, audit = convert_discovery(self.save(data))
        self.assertEqual(len(rows), 2)
        self.assertEqual(audit["candidates"][0]["provider_representation_fields"], ["title"])
        self.assertTrue(all(r["identity_status"] == "unverified" for r in rows))
        self.assertEqual(audit["observations"][0]["observation"]["payload"]["title"],
                         publisher["payload"]["title"])
        for diff in ({"authors": ["Another Example"]}, {"volume": "18"}, {"standard_numbers": []},
                     {"journal": "Other journal"}, {"pages": "12"}, {"year": "2023"},
                     {"type": "review"}, {"is_retracted": True}, {"issue": "4"}):
            with self.subTest(change=diff):
                changed = copy.deepcopy(data)
                changed["candidates"][0]["observations"][1]["payload"].update(diff)
                self.assertFalse(convert_discovery(self.save(changed))[0])
        for replacement in ("&amp;alpha;", "&amp;Beta;", "beta", "β+", "β‒3", "γ"):
            changed = copy.deepcopy(data)
            c = changed["candidates"][0]
            title = c["observations"][0]["payload"]["title"][0].replace("&amp;beta;", replacement)
            c["observations"][0]["payload"]["title"] = c["conflicts"]["title"][0] = [title]
            self.assertFalse(convert_discovery(self.save(changed))[0], replacement)

    def test_openalex_med_display_variants_require_independent_publication_and_name_match(self):
        for has_publisher in (False, True):
            data = self.with_openalex(crossref=has_publisher)
            rows, provenance = convert_discovery(self.save(data))
            self.assertEqual(len(rows), 2 + has_publisher, provenance["candidates"])
            self.assertFalse(provenance["candidates"][0]["withheld"])
            self.assertTrue(all(row["identity_status"] == "unverified" for row in rows))
            self.assertEqual(rows[-2]["authors"], ["Alice Example"])
            for diff in ({"year": "2024"}, {"volume": "22"}, {"pages": "12"}, {"pmid": "299"},
                         {"authors": ["Another Example"]}, {"pmcid": "PMC666"}, {"is_retracted": True},
                         {"standard_numbers": []}, {"standard_numbers": ["1872-2059"]}):
                with self.subTest(change=diff, crossref=has_publisher):
                    changed = copy.deepcopy(data)
                    changed["candidates"][0]["observations"][-1]["payload"].update(diff)
                    rows, provenance = convert_discovery(self.save(changed))
                    self.assertFalse(rows)
                    self.assertTrue(provenance["candidates"][0]["withheld"])

    def test_openalex_must_not_override_a_wrong_number_author_initial_or_publisher(self):
        for field in ("title", "initials", "publisher"):
            data = self.with_openalex()
            candidate, = data["candidates"]
            publisher, med, other = candidate["observations"]
            if field == "title":
                other["payload"]["title"] = other["payload"]["title"].replace("3 mW", "4 mW")
                candidate["conflicts"]["title"][-1] = other["payload"]["title"]
            elif field == "publisher":
                publisher["payload"]["author"][0]["family"] = "Mismatch"
            else:
                med["payload"]["authorList"]["author"][0]["initials"] = "ZZ"
            self.assertFalse(convert_discovery(self.save(data))[0])

    def journal_indexes(self, med):
        data = self.with_openalex()
        candidate, = data["candidates"]
        publisher, indexed, alex = candidate["observations"]
        title = "Energy transfer in a 3 mW sensor"
        publisher["payload"].update(title=[title], page="e23014", author=[
            {"given": "Alice" if med else "Alice B.", "family": "Example"}])
        indexed["payload"].update(title=title + ".", pageInfo="e23014")
        alex["payload"].update(title=title, pages="e23014")
        doaj = dict(doi="10.1000/test", title=title + ".", authors=["Alice Example" if med else "Alice B Example"],
                    year="2025", journal="Synthetic journal", volume="21", issue="", pages="e23014",
                    standard_numbers=["1234-5678"], abstract="", doaj_article="0" * 32)
        extra = dict(payload=doaj, request_id=4, route={"kind": "query", "provider": "doaj",
                                                       "query": "sensor", "route_class": "user_keyword"})
        candidate["observations"] = [publisher, indexed, alex, extra] if med else [publisher, extra]
        candidate["conflicts"]["title"] = [[title], title + "."]
        if med:
            candidate["conflicts"]["title"].append(title)
        else:
            candidate["identifiers"] = ["doi:10.1000/test"]
            del candidate["conflicts"]["source"]
        return data

    def test_doaj_and_crossref_allow_a_period_on_the_same_middle_initial_only(self):
        data = self.journal_indexes(med=False)
        rows, info = convert_discovery(self.save(data))
        self.assertEqual(len(rows), 2)
        self.assertFalse(info["candidates"][0]["withheld"])
        self.assertTrue(all(r["identity_status"] == "unverified" for r in rows))
        for name in ("Alice Example", "Alice Bee Example", "Alice C Example", "Example B Alice", "A B Example"):
            changed = copy.deepcopy(data)
            changed["candidates"][0]["observations"][-1]["payload"]["authors"] = [name]
            self.assertFalse(convert_discovery(self.save(changed))[0])

    def test_multiple_agreeing_indexes_cannot_overrule_a_conflicting_provider(self):
        data = self.journal_indexes(med=True)
        rows, info = convert_discovery(self.save(data))
        self.assertEqual(len(rows), 4)
        self.assertEqual(info["candidates"][0]["conflicts"], data["candidates"][0]["conflicts"])
        for index, diff in ((0, {"page": "e23015"}), (0, dict(type="posted-content")),
                            (1, {"pmid": "121"}), (2, {"authors": ["Alan Example"]}),
                            (3, {"authors": ["Alice X Example"]}), (3, {"pages": ""}),
                            (3, {"standard_numbers": ["1930-0001"]}), (3, {"journal": "Another journal"})):
            with self.subTest(index=index, diff=diff):
                changed = copy.deepcopy(data)
                changed["candidates"][0]["observations"][index]["payload"].update(diff)
                self.assertFalse(convert_discovery(self.save(changed))[0])

    def test_dotted_uppercase_i_needs_the_same_valid_author_id_and_other_names(self):
        data = self.provider_pair()
        partner, med = data["candidates"][0]["observations"]
        author = med["payload"]["authorList"]["author"][0]
        author.update(lastName="Demir", fullName="Demir A",
                      authorId={"type": "ORCID", "value": "0000-0002-1825-0097"})
        publisher = partner["payload"]["author"][0]
        publisher.update(family="DEMİR", ORCID="https://orcid.org/0000-0002-1825-0097")
        rows, audit = convert_discovery(self.save(data))
        self.assertEqual([r["authors"] for r in rows], [["Alice Demir"], ["Alice Demir"]])
        self.assertEqual(audit["observations"][0]["observation"], partner)
        for changes in (dict(ORCID=None), dict(ORCID="https://orcid.org/0000-0001-5109-3700"),
                        dict(given="Albert"), dict(family="DÉMİR"), dict(family="DEMİRSON")):
            with self.subTest(changes=changes):
                case = copy.deepcopy(data)
                case["candidates"][0]["observations"][0]["payload"]["author"][0].update(changes)
                self.assertFalse(convert_discovery(self.save(case))[0])
        author["authorId"]["value"] = "0000-0002-1825-0096"
        publisher["ORCID"] = "https://orcid.org/0000-0002-1825-0096"
        self.assertFalse(convert_discovery(self.save(data))[0])

    def test_abbreviated_given_name_still_requires_every_other_word_and_initial(self):
        data = self.provider_pair()
        partner, med = data["candidates"][0]["observations"]
        author = med["payload"]["authorList"]["author"][0]
        author.update(firstName="Md Abdullah", initials="MA", fullName="Example MA")
        publisher = partner["payload"]["author"][0]
        publisher.update(given="Md. Abdullah")
        self.assertEqual(len(convert_discovery(self.save(data))[0]), 2)
        for name in ("M. Abdullah", "Md. Alice", "Md. A.", "Md. Abdullah L.", "Md."):
            publisher["given"] = name
            self.assertFalse(convert_discovery(self.save(data))[0])

    def test_same_doi_matching_provider_labels_and_title_typography_reach_screening_only(self):
        data = self.provider_pair()
        candidate = data["candidates"][0]
        rows, provenance = convert_discovery(self.save(data))
        self.assertEqual(len(rows), 2)
        summary, = provenance["candidates"]
        self.assertEqual(summary["provider_representation_fields"], ["source", "title"])
        self.assertFalse(summary["withheld"])
        self.assertEqual(summary["conflicts"], candidate["conflicts"])
        self.assertEqual([item["observation"] for item in provenance["observations"]], candidate["observations"])
        self.assertEqual(rows[1]["authors"], ["Alice Example"])
        merged, = merge_records([Record.from_dict(row) for row in rows], keyword_topic(["sensor"]))
        self.assertEqual(len([s for s in merged.source_ids if s.startswith("discovery:")]), 2)
        self.assertEqual((merged.identity_status, merged.review_status), ("unverified", "pending"))
        self.assertFalse(merged.evidence)

    def test_crossref_container_and_publisher_are_readable_but_source_fields_stay_verbatim(self):
        data = report()
        observation = data["candidates"][0]["observations"][0]
        observation["payload"].update({"container-title": ["Design &amp; Materials"],
                                       "publisher": "R&amp;D Press", "title": ["A MoS\n   <sub>2</sub> layer"]})
        rows, provenance = convert_discovery(self.save(data))
        row, = rows
        self.assertEqual((row["journal"], row["publisher"]), ("Design & Materials", "R&D Press"))
        self.assertEqual(row["title"], "A MoS2 layer")
        self.assertEqual(provenance["observations"][0]["observation"], observation)
        observation["payload"].update({"container-title": ["A&notebooks &amp; B  C"],
                                        "publisher": "R&copying &amp;lt;"})
        rows, _ = convert_discovery(self.save(data))
        self.assertEqual(rows[0]["journal"], "A&notebooks & B  C")
        self.assertEqual(rows[0]["publisher"], "R&copying &lt;")

    def test_same_doi_and_title_do_not_hide_incompatible_citation_details(self):
        for change, field in (
            ({"volume": "17"}, "volume"), ({"issue": "1"}, "issue"),
            ({"page": "81-85"}, "pages"), ({"page": "71-82"}, "pages"),
            ({"ISSN": ["2049-3630"]}, "ISSN"),
            ({"container-title": ["Other Journal"], "ISSN": []}, "journal"),
        ):
            for reverse in (False, True):
                with self.subTest(change=change, reverse=reverse):
                    data, pub, _ = self.dated_pair()
                    pub["issued"] = {"date-parts": [[2025]]}
                    pub.update(change)
                    candidate = data["candidates"][0]
                    if reverse:
                        candidate["observations"].reverse()
                    rows, audit = convert_discovery(self.save(data))
                    self.assertFalse(rows)
                    self.assertIn(field, audit["candidates"][0]["computed_conflicts"])
                    self.assertEqual([o["observation"] for o in audit["observations"]], candidate["observations"])

    def test_repeated_provider_does_not_override_different_issue(self):
        data, pub, _ = self.dated_pair()
        pub["issued"] = {"date-parts": [[2025]]}
        observations = data["candidates"][0]["observations"]
        observations.append(copy.deepcopy(observations[0]))
        observations[-1]["payload"]["issue"] = "4"
        rows, audit = convert_discovery(self.save(data))
        self.assertFalse(rows)
        self.assertEqual(audit["candidates"][0]["computed_conflicts"]["issue"], ["3", "4"])

    def test_unequal_author_counts_remain_visible_in_the_import_report(self):
        from litsearch.review_queue import write_import_issues

        data, pub, _ = self.dated_pair()
        pub["author"].append({"given": "Alice", "family": "EXAMPLE"})
        rows, audit = convert_discovery(self.save(data))
        self.assertFalse(rows)
        self.assertEqual(audit["candidates"][0]["computed_conflicts"]["author_count"], [1, 2])
        write_import_issues(self.root, audit)
        with (self.root / "import_issues.csv").open(encoding="utf-8-sig", newline="") as stream:
            hints = list(csv.DictReader(stream))
        self.assertEqual([row["作者条目数"] for row in hints], ["2", "1"])
        for row in hints:
            self.assertIn("作者条目数", row["下一步"])
            self.assertEqual((row["卷"], row["期"], row["页码"], row["ISSN"]), ("7", "3", "71-85", "0378-5955"))

    def dated_pair(self):
        data = self.provider_pair()
        pub, med = [r["payload"] for r in data["candidates"][0]["observations"]]
        pub.update({"published": {"date-parts": [[2024, 12, 13]]},
                    "issued": {"date-parts": [[2024, 12, 13]]},
                    "published-online": {"date-parts": [[2024, 12, 13]]},
                    "published-print": {"date-parts": [[2025, 3]]},
                    "volume": "7", "issue": "3", "page": "71-85", "ISSN": ["0378-5955"]})
        med.update(journalInfo={"journal": {"title": "Synthetic Journal", "issn": "0378-5955"},
                                "volume": "7", "issue": "3", "yearOfPublication": 2025,
                                "printPublicationDate": "2025-03-01"},
                   pageInfo="71-85", firstPublicationDate="2025-03-01",
                   pubTypeList={"pubType": ["Journal Article"]})
        return data, pub, med

    def test_distinct_explicit_online_and_print_dates_remain_auditable_in_both_orders(self):
        for reverse in (True, False):
            data, pub, _ = self.dated_pair()
            observations = data["candidates"][0]["observations"]
            observations.append(copy.deepcopy(observations[0]))
            if reverse:
                observations.reverse()
            rows, history = convert_discovery(self.save(data))
            self.assertEqual([r["year"] for r in rows], ["2025"] * 3)
            self.assertEqual([r["observation"] for r in history["observations"]], observations)
            meta, = history["candidates"]
            self.assertEqual(meta["computed_conflicts"], {"year": ["2024", "2025"]})
            self.assertEqual(meta["publication_dates"],
                             {"online": "2024-12-13", "print": "2025-03", "selected_year": "2025"})
            self.assertFalse(meta["withheld"])
            merged, = merge_records([Record.from_dict(row) for row in rows], keyword_topic(["sensor"]))
            self.assertEqual((merged.year, merged.identity_status, merged.review_status),
                             ("2025", "unverified", "pending"))
            self.assertFalse(merged.evidence)

    def test_paired_dates_are_visible_on_the_offline_screen_and_in_a_single_csv_row(self):
        from litsearch import cli, discovery
        from tests.test_discovery import FakeClient, crossref_page, page

        _, pub, med = self.dated_pair()
        fake = FakeClient(lambda url: crossref_page([pub]) if "api.crossref.org" in url else page(rows=[med]))
        plan = discovery.build_plan(keyword_topic(["sensor"]), [], [], discovery.Budgets(depth=0),
                                    sources=["europepmc", "crossref"])
        capture, out = self.root / "capture", self.root / "screen"
        with network_blocked():
            discovery.execute(plan, capture, online=True, client=fake)
            self.assertEqual(cli.main(["--from-discovery", str(capture), "--out-dir", str(out),
                                      "--skip-download", "--skip-pdf-extraction", "--cache-dir", str(out / "cache"),
                                      "--pdf-dir", str(out / "empty")]), 0)
        with (out / "publication_dates.csv").open(encoding="utf-8-sig", newline="") as fh:
            line, = csv.DictReader(fh)
        self.assertEqual([line[k] for k in ("DOI", "在线发表", "纸刊出版", "初筛年份")],
                         ["10.1000/test", "2024-12-13", "2025-03", "2025"])
        self.assertIn('href="publication_dates.csv"', (out / "review_overview.html").read_text(encoding="utf8"))
        self.assertFalse((out / "import_issues.csv").exists())
        self.assertEqual(json.loads((out / "review_ready.json").read_bytes()), [])

    def test_unexplained_year_differences_still_require_review(self):
        for field, value in (
            ("published-print", None), ("published-online", None), ("issued", {"date-parts": [[2023]]}),
            ("published", {"date-parts": [[2024, 10]]}), ("published-online", {"date-parts": [[2024, 2, 30]]}),
            ("published-print", {"date-parts": [[2025]]}), ("published-print", {"date-parts": [[2025, 4]]}),
            ("published-print", {"date-parts": [[2025, 3], [2026, 3]]}),
            ("published-print", {"date-parts": [[2025, 3, True]]}), ("volume", "8"), ("issue", ""),
            ("ISSN", ["1234-5679"]), ("container-title", ["Different Journal"]), ("page", "71-89"),
            ("type", "posted-content"), ("author", [{"family": "Example", "given": "Alex"}]),
        ):
            with self.subTest(field=field, value=value):
                data, pub, _ = self.dated_pair()
                pub[field] = value
                self.assertEqual(convert_discovery(self.save(data))[0], [])
        for field, value in (
            ("firstPublicationDate", "2026-01-01"), ("electronicPublicationDate", "2023-03-17"),
            ("printPublicationDate", "2025-02-29"), ("yearOfPublication", 2024),
            ("printPublicationDate", None), ("printPublicationDate", ["2025-03-01"]),
        ):
            with self.subTest(field=field, value=value):
                data, _, med = self.dated_pair()
                target = med["journalInfo"] if field in med["journalInfo"] else med
                target[field] = value
                self.assertEqual(convert_discovery(self.save(data))[0], [])
        for index, field in ((0, "published-print"), (1, "journalInfo")):
            data, _, _ = self.dated_pair()
            observations = data["candidates"][0]["observations"]
            observations.append(copy.deepcopy(observations[index]))
            del observations[-1]["payload"][field]
            self.assertEqual(convert_discovery(self.save(data))[0], [])

    def test_exact_title_preprint_keeps_type_and_middle_initial_in_raw_observations(self):
        data = self.provider_pair()
        candidate = data["candidates"][0]
        pub, epmc = [o["payload"] for o in candidate["observations"]]
        pub.update(type="posted-content", title=["Synthetic sensor measurements"],
                   author=[{"given": "Alice", "family": "Example"}, {"given": "Grace M.", "family": "Sample"}])
        epmc.update(source="PPR", id="PPR172", title=pub["title"][0], pubTypeList={"pubType": ["Preprint"]})
        epmc.pop("pmid")
        epmc["authorList"]["author"].append({"firstName": "Grace", "lastName": "Sample",
                                           "fullName": "Sample GM", "initials": "GM"})
        candidate.update(identifiers=["doi:10.1000/test", "epmc:PPR:PPR172"],
                         conflicts={"source": ["Crossref", "PPR"]})
        rows, provenance = convert_discovery(self.save(data))
        self.assertEqual(len(rows), 2)
        self.assertEqual(provenance["observations"][1]["observation"]["payload"], epmc)
        merged, = merge_records([Record.from_dict(row) for row in rows], keyword_topic(["sensor"]))
        self.assertCountEqual(merged.publication_types, ["Preprint", "posted-content"])
        self.assertEqual(merged.identity_status, "unverified")

    def test_initial_stops_and_word_hyphens_do_not_hide_an_ordered_match(self):
        data = self.provider_pair()
        candidate = data["candidates"][0]
        pub, epmc = [o["payload"] for o in candidate["observations"]]
        epmc["title"] = "Fibre-Based low-temperature sensor at 3 mW."
        pub["title"] = ["Fibre‐Based low‑temperature sensor at 3 mW"]
        candidate["conflicts"]["title"] = [pub["title"], epmc["title"]]
        epmc["authorList"]["author"] = [
            {"firstName": "Alice J", "lastName": "Example", "initials": "AJ", "fullName": "Example AJ"},
            {"firstName": "K C", "lastName": "Sample", "initials": "KC", "fullName": "Sample KC"}]
        for second in ("K. C.", "K.C."):
            pub["author"] = [{"given": "Alice J.", "family": "Example"}, {"given": second, "family": "Sample"}]
            rows, provenance = convert_discovery(self.save(data))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[1]["authors"], ["Alice J Example", "K C Sample"])
            self.assertEqual(provenance["observations"][0]["observation"]["payload"], pub)
            merged, = merge_records([Record.from_dict(row) for row in rows], keyword_topic(["sensor"]))
            self.assertEqual((merged.identity_status, merged.review_status), ("unverified", "pending"))
            self.assertEqual(merged.input_conflicts, [])
        for change in ({"given": "K. D."}, {"given": "K.. C."}, {"given": "K. Christopher"},
                       {"given": "K. C.", "suffix": "Jr."}, {"given": "K. C.", "family": "Other"}):
            case = copy.deepcopy(data)
            case["candidates"][0]["observations"][0]["payload"]["author"][1].update(change)
            with self.subTest(change=change):
                self.assertEqual(convert_discovery(self.save(case))[0], [])
        for left, right in (("Sensor at -3 mW", "Sensor at ‐3 mW"), ("p-A", "p−A"),
                            ("Fibre-Based", "Fibre Based"), ("D-sensor", "L‐sensor")):
            epmc["title"], pub["title"] = left, [right]
            candidate["conflicts"]["title"] = [pub["title"], epmc["title"]]
            with self.subTest(left=left):
                self.assertEqual(convert_discovery(self.save(data))[0], [])

    def test_provider_label_is_not_enough_to_override_real_or_incomplete_conflicts(self):
        for change in (
            {"pubYear": "2024"}, {"pubYear": ""}, {"pmid": "999"}, {"source": "PMC"},
            {"DOI": "10.1000/other"}, {"doi": "10.1000/other"}, {"authorList": {"author": []}},
            {"authorList": {"author": [{"firstName": "Albert", "lastName": "Example"}]}},
            {"authorList": {"author": [{"firstName": "Alice", "lastName": "Example", "fullName": "Other X"}]}},
            {"title": "Synthetic alpha- and beta-sensor response of 3 MW"},
            {"title": "Synthetic alpha- and beta-sensor response of 3.5 mW"},
            {"title": "Synthetic alpha- and alpha-sensor response of 3 mW"},
            {"title": "Synthetic alpha- and beta-sensor response of −3 mW"},
        ):
            with self.subTest(change=change):
                data = self.provider_pair()
                candidate = data["candidates"][0]
                candidate["observations"][1]["payload"].update(change)
                if "title" in change:
                    candidate["conflicts"]["title"][1] = change["title"]
                rows, provenance = convert_discovery(self.save(data))
                self.assertEqual(rows, [])
                self.assertTrue(provenance["candidates"][0]["withheld"])
        for change in ("undeclared_source", "wrong_route", "missing_author", "extra_id", "extra_field", "fake_title"):
            with self.subTest(change=change):
                data = self.provider_pair()
                candidate = data["candidates"][0]
                partner = candidate["observations"][0]
                if change == "undeclared_source":
                    candidate["conflicts"]["source"] = ["MED", "Not Crossref"]
                if change == "wrong_route":
                    partner["route"]["provider"] = "europepmc"
                if change == "missing_author":
                    partner["payload"].pop("author")
                if change == "extra_id":
                    candidate["identifiers"].append("epmc:PPR:PPR101")
                if change == "extra_field":
                    candidate["conflicts"]["other"] = ["unknown"]
                if change == "fake_title":
                    candidate["conflicts"]["title"][0] = ["Unobserved title"]
                self.assertEqual(convert_discovery(self.save(data))[0], [])

    def test_untrusted_records_and_exact_observation_provenance(self):
        data = report()
        self.save(data)
        digest = hashlib.sha256(self.source.read_bytes()).hexdigest()
        with network_blocked():
            result = bridge(self.source, self.root / "output")
        self.assertFalse(result["scientific_approval"])
        self.assertEqual(result["source_sha256"], digest)
        records = _load_records(self.root / "output/records.json")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].identity_status, "unverified")
        self.assertEqual(records[0].review_status, "pending")
        self.assertEqual(records[0].evidence, [])
        self.assertEqual(records[0].year, "2025")
        provenance = json.loads((self.root / "output/provenance.json").read_text())
        self.assertEqual(provenance["observations"][0]["observation"], data["candidates"][0]["observations"][0])
        self.assertIn(provenance["observations"][0]["source_id"], records[0].source_ids)
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), digest)

    def test_conflicting_candidate_is_withheld_from_core_input(self):
        data = report()
        second = copy.deepcopy(data["candidates"][0]["observations"][0])
        second["payload"]["title"] = ["Synthetic second title"]
        second["request_id"] = 2
        data["candidates"][0]["observations"].append(second)
        data["candidates"][0]["conflicts"] = {"title": [["Synthetic first title"], ["Synthetic second title"]]}
        self.save(data)
        bridge(self.source, self.root / "conflict")
        rows = _load_records(self.root / "conflict/records.json")
        provenance = json.loads((self.root / "conflict/provenance.json").read_text())
        self.assertEqual(rows, [])
        self.assertEqual(len(provenance["observations"]), 2)
        self.assertEqual(provenance["candidates"][0]["conflicts"], data["candidates"][0]["conflicts"])
        self.assertTrue(all(x["unresolved_reason"] == "withheld_conflicting_candidate"
                            for x in provenance["observations"]))

    def test_undeclared_conflicts_are_recomputed_and_do_not_hide_clean_candidates(self):
        data = report()
        conflict = data["candidates"][0]
        second = copy.deepcopy(conflict["observations"][0])
        second["payload"]["title"] = ["Conflicting second title"]
        conflict["observations"].append(second)
        clean = copy.deepcopy(report()["candidates"][0])
        clean["candidate_id"] = "doi:10.1000/clean"
        clean["identifiers"] = ["doi:10.1000/clean"]
        clean["observations"][0]["payload"]["DOI"] = "10.1000/clean"
        data["candidates"].append(clean)
        rows, provenance = convert_discovery(self.save(data))
        self.assertEqual([row["doi"] for row in rows], ["10.1000/clean"])
        self.assertIn("title", provenance["candidates"][0]["computed_conflicts"])
        self.assertEqual(provenance["counts"]["withheld_conflicting_candidates"], 1)

    def test_partial_coverage_and_source_metadata_are_retained(self):
        data = report()
        data.update(status="partial", coverage=[{"status": "budget_truncated"}],
                    seed_routes=[{"seed": {"doi": "10.1000/test"}}], errors=[{"reason": "timeout"}],
                    truncations=[{"reason": "request_budget"}], edges=[{"from": "a", "to": "b"}],
                    identity_redirects={"a": "b"}, counts={"requests": 10})
        _, provenance = convert_discovery(self.save(data))
        self.assertEqual(provenance["input_metadata"], {key: value for key, value in data.items()
                                                      if key not in {"candidates", "unresolved_references"}})

    def test_europe_pmc_observation_is_normalized_and_untrusted(self):
        data = report()
        candidate = data["candidates"][0]
        candidate["identifiers"].append("epmc:MED:12345")
        candidate["observations"][0]["payload"] = {
            "source": "MED", "id": "12345", "doi": "10.1000/test", "title": "Synthetic PMC title",
            "pubYear": "2024", "authorList": {"author": [{"fullName": "Example A"}]},
            "journalInfo": {"journal": {"title": "Synthetic journal"}, "volume": "1"},
            "pubTypeList": {"pubType": ["Journal Article"]}}
        rows, provenance = convert_discovery(self.save(data))
        self.assertEqual(rows[0]["pmid"], "12345")
        self.assertEqual(rows[0]["authors"], ["Example A"])
        self.assertEqual(rows[0]["identity_status"], "unverified")
        rows[0]["publication_types"].clear()
        original = provenance["observations"][0]["observation"]["payload"]
        self.assertEqual(original["pubTypeList"]["pubType"], ["Journal Article"])

    def reference_pair(self):
        data = self.provider_pair()
        candidate, = data["candidates"]
        query = candidate["observations"][1]
        item = query["payload"]
        item.update(authorString="Example A.", pageInfo="61", pubTypeList={"pubType": ["Journal Article"]},
                    journalInfo={"volume": "9", "journal": {"medlineAbbreviation": "J Testing"}})
        ref = {key: item[key] for key in ("source", "id", "title", "authorString", "pageInfo")}
        ref.update(pubYear=2025, journalAbbreviation="J Testing", volume="9",
                   match="Y", citationType="JOURNAL ARTICLE", citedOrder=2)
        route = {"provider": "europepmc", "kind": "references", "direction": "backward",
                 "seed": {"source": "MED", "id": "182"}, "depth": 1}
        candidate.update(candidate_id="epmc:MED:172", conflicts={"pubYear": ["2025", 2025]},
                         observations=[query, {"route": route, "payload": ref, "request_id": 3}])
        return data

    def test_reference_year_representation_preserves_only_the_query(self):
        for reverse in (False, True):
            data = self.reference_pair()
            candidate, = data["candidates"]
            if reverse:
                candidate["observations"].reverse()
                candidate["conflicts"]["pubYear"].reverse()
            rows, info = convert_discovery(self.save(data))
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["pmid"], rows[0]["year"], rows[0]["identity_status"]),
                             ("172", "2025", "unverified"))
            meta, = info["candidates"]
            self.assertEqual(meta["conflicts"], candidate["conflicts"])
            self.assertEqual(meta["provider_representation_fields"], ["pubYear"])
            link = info["observations"][0 if reverse else 1]
            self.assertIsNone(link["record_index"])
            self.assertEqual(link["unresolved_reason"], "Expected string: pubYear")
            self.assertIs(type(link["observation"]["payload"]["pubYear"]), int)
            self.assertNotIn(link["source_id"], rows[0]["source_ids"])

    def test_reference_year_representation_never_removes_other_concerns(self):
        for change in ({"pubYear": 2024}, {"pubYear": 2025.0}, {"id": "183"}, {"authorString": "Other A."},
                       {"volume": "8"}, {"title": "Other"}, {"match": "N"}, {"pmcid": "PMC222"},
                       {"doi": "10.1000/other"}, {"commentCorrectionList": {}}, {"pubType": "Retracted Publication"}):
            with self.subTest(change=change):
                data = self.reference_pair()
                data["candidates"][0]["observations"][1]["payload"].update(change)
                rows, info = convert_discovery(self.save(data))
                self.assertEqual(rows, [])
                self.assertTrue(info["candidates"][0]["withheld"])
        for change in ({"seed": {"source": "MED", "id": "172"}}, {"kind": "citations"}, {"provider": "other"},
                       {"seed": {"source": "MED", "id": "182", "doi": "10.1000/other"}}, {"depth": True}):
            data = self.reference_pair()
            data["candidates"][0]["observations"][1]["route"].update(change)
            self.assertEqual(convert_discovery(self.save(data))[0], [])

    def test_reference_year_representation_requires_valid_independent_inputs(self):
        for request_id in (None, 0, 2):
            with self.subTest(request_id=request_id):
                data = self.reference_pair()
                data["candidates"][0]["observations"][1]["request_id"] = request_id
                self.assertEqual(convert_discovery(self.save(data))[0], [])
        data = self.reference_pair()
        query, ref = data["candidates"][0]["observations"]
        ref["payload"]["issn"] = query["payload"]["journalInfo"]["journal"]["issn"] = {"bad": 1}
        self.assertEqual(convert_discovery(self.save(data))[0], [])

    def test_reference_year_representation_does_not_clear_query_alerts(self):
        types = ("Retracted Publication", "Published Erratum", "Expression of Concern",
                 "Corrected and Republished Article", "Retraction of Publication")
        for change in (*({"pubTypeList": {"pubType": ["Journal Article", kind]}} for kind in types),
                       {"commentCorrectionList": {"commentCorrection": [
                           {"source": "MED", "type": "Erratum in", "id": "12345"}]}}):
            with self.subTest(change=change):
                data = self.reference_pair()
                data["candidates"][0]["observations"][0]["payload"].update(change)
                self.assertEqual(convert_discovery(self.save(data))[0], [])
        data = self.reference_pair()
        for obs in data["candidates"][0]["observations"]:
            obs["payload"]["title"] = "Expression of concern: a paper"
        self.assertEqual(convert_discovery(self.save(data))[0], [])

    def test_reference_year_representation_respects_capture_boundaries(self):
        data = self.reference_pair()
        query, ref = data["candidates"][0]["observations"]
        query["batch"] = 1
        ref["request_id"] = query["request_id"]
        self.assertEqual(convert_discovery(self.save(data))[0], [])
        for batch, expected in ((1, 0), (2, 1), (False, 0), ([], 0)):
            with self.subTest(batch=batch):
                ref["batch"] = batch
                self.assertEqual(len(convert_discovery(self.save(data))[0]), expected)

    def test_readable_copy_cannot_hide_an_unresolved_identity_or_notice(self):
        for extra in ({"updated-by": {"unexpected": True}},
                      {"title": "broken", "update-to": [{"DOI": "10.1000/original", "type": "erratum"}]},
                      {"source": "MED", "id": "0"}, {"DOI": "10.1000/conflict"}):
            with self.subTest(extra=extra):
                data = report()
                candidate = data["candidates"][0]
                bad = copy.deepcopy(candidate["observations"][0])
                bad["payload"].update(extra)
                candidate["observations"].append(bad)
                records, provenance = convert_discovery(self.save(data))
                self.assertEqual(records, [])
                self.assertTrue(provenance["candidates"][0]["withheld_unresolved_id_or_notice"])
                self.assertEqual(provenance["counts"]["withheld_conflicting_candidates"], 1)

    def test_unsupported_or_malformed_metadata_is_retained_as_unresolved(self):
        data = report()
        data["candidates"][0]["observations"][0]["payload"]["title"] = "wrong schema"
        rows, provenance = convert_discovery(self.save(data))
        self.assertEqual(rows, [])
        self.assertEqual(provenance["counts"]["unresolved_observations"], 1)
        self.assertIsNone(provenance["observations"][0]["record_index"])

    def test_candidate_identifier_mismatch_is_not_exported(self):
        data = report()
        data["candidates"][0]["observations"][0]["payload"]["DOI"] = "10.1000/other"
        rows, provenance = convert_discovery(self.save(data))
        self.assertEqual(rows, [])
        self.assertIn("disagrees", provenance["observations"][0]["unresolved_reason"])

    def test_offline_plan_and_invalid_top_level_fail_without_output(self):
        for data in ({"schema_version": 2, "status": "offline_plan"},
                     {"schema_version": True}, {"schema_version": 2, "status": "failed"},
                     {"schema_version": 2, "status": []}):
            self.save(data)
            with self.subTest(data=data):
                self.assertEqual(main([str(self.source), "--out-dir", str(self.root / "out")]), 2)
                self.assertFalse((self.root / "out").exists())

    def test_duplicate_keys_nonfinite_and_excessive_input_reject(self):
        for raw in ('{"schema_version":2,"schema_version":2}', '{"schema_version":NaN}'):
            self.source.write_text(raw, encoding="utf-8")
            with self.assertRaises(ValueError):
                convert_discovery(self.source)
        self.save(report())
        from unittest.mock import patch
        with patch("litsearch.discovery_bridge.MAX_INPUT_BYTES", 20), self.assertRaisesRegex(ValueError, "30 MiB"):
            convert_discovery(self.source)

    def test_output_is_new_and_partial_status_is_preserved(self):
        data = report()
        data["status"] = "partial"
        self.save(data)
        out = self.root / "output"
        result = bridge(self.source, out)
        before = (out / "records.json").read_bytes()
        self.assertEqual(result["input_status"], "partial")
        with self.assertRaises(ValueError):
            bridge(self.source, out)
        self.assertEqual((out / "records.json").read_bytes(), before)

    def test_normalized_rows_are_valid_records_without_unknown_fields(self):
        rows, _ = convert_discovery(self.save(report()))
        self.assertEqual(Record.from_dict(rows[0]).to_dict(), rows[0])

    def test_shape_budget_counts_root_and_each_occurrence_of_a_shared_list(self):
        # Each appearance of the same list costs 1,000 nodes including its container.
        item = [None] * 999
        data = [item] * 999 + [None] * 999
        _bounded_shape(data)  # One million, including the root.
        data.append(None)
        with self.assertRaisesRegex(ValueError, "node budget"):
            _bounded_shape(data)

    def test_shape_budget_checks_depth_before_requesting_another_sibling(self):
        class WideList(list):
            def __iter__(self):
                yield None
                raise AssertionError("read past the first node over the depth limit")

        def wrap(value):
            for i in range(64):
                value = [value] if i % 2 else {"item": value}
            return value

        for leaf in (None, [], {}):
            _bounded_shape(wrap(leaf))
        cycle = []
        cycle.append(cycle)
        for data in (wrap(WideList()), wrap({"child": 1}), cycle):
            with self.assertRaisesRegex(ValueError, "nesting"):
                _bounded_shape(data)

    def test_excessively_nested_provenance_is_rejected_before_writing(self):
        data = report()
        nested = {}
        data["candidates"][0]["observations"][0]["route"]["nested"] = nested
        for _ in range(70):
            nested["next"] = {}
            nested = nested["next"]
        self.save(data)
        with self.assertRaisesRegex(ValueError, "nesting"):
            bridge(self.source, self.root / "output")
        self.assertFalse((self.root / "output").exists())
