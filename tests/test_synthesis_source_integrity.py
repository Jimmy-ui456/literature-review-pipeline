"""Exercise cross-run holds against checksummed synthetic snapshots, entirely offline."""
from __future__ import annotations

import hashlib
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch import outputs, reading_groups, synthesis_sources
from litsearch.synthesis_sources import Catalog, load_catalog
from tests.synthesis_fixture import fixture, read, save

DOI = "10.1234/synthetic-validation"
NOTICE = "10.1234/notice"


def checksum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class SourceIntegrityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        network = patch("socket.socket.connect", side_effect=AssertionError("unexpected network"))
        network.start()
        cls.addClassCleanup(network.stop)
        cls.source = fixture(Path(temp.name) / "source")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def history(self, name="history", **fields):
        folder = self.root / name
        folder.mkdir()
        manifest = read(self.source / "run_manifest.json")
        manifest.pop("review_input", None)
        save(folder / "topic_snapshot.json", manifest["topic"])
        row = dict(title="Synthetic paper", doi=NOTICE, topic_hash=manifest["topic_hash"], evidence=[])
        row.update(fields)
        manifest["counts"].update(review_ready=0, deduplicated=1, retained=0)
        manifest["reference_exports"]["records"] = 0
        manifest["reference_exports"]["sha256"]["review_ready.json"] = checksum(
            save(folder / "review_ready.json", []))
        for file, rows in (("all_screened_records.json", [row]), ("literature_records.json", [])):
            manifest["record_files_sha256"][file] = checksum(save(folder / file, rows))
        save(folder / "run_manifest.json", manifest)
        return folder

    def assert_held(self, *folders):
        for order in ([self.source, *folders], [*reversed(folders), self.source]):
            catalog = load_catalog(order)
            self.assertEqual(len(catalog.claims), 2)
            self.assertTrue(all(c.caution for c in catalog.claims.values()))
        return catalog

    def test_matching_files_share_only_signatures_within_one_catalog(self):
        other = shutil.copytree(self.source, self.root / "copy")
        files = ("all_screened_records.json", "literature_records.json")
        unique = {checksum(other / f): len(read(other / f)) for f in files}
        with (patch.object(reading_groups, "_signature", wraps=reading_groups._signature) as sign,
              patch.object(outputs, "read_bounded", wraps=outputs.read_bounded) as check,
              patch.object(outputs, "loads", wraps=outputs.loads) as decode,
              patch.object(synthesis_sources, "_check_approvals", wraps=synthesis_sources._check_approvals) as replay):
            for n in (1, 2):
                catalog = load_catalog([self.source, other])
                self.assertEqual(check.call_count, 4 * n)
                expected = [p / name for p in (self.source, other) for name in reversed(files)]
                self.assertEqual([call.args[0] for call in check.call_args_list], expected * n)
                # Each load decodes the first candidate list and both complete screens.
                self.assertEqual(decode.call_count, 3 * n)
                decoded = [expected[i].read_bytes() for i in (0, 1, 3)]
                self.assertEqual([call.args[0] for call in decode.call_args_list], decoded * n)
                self.assertEqual(replay.call_count, 2 * n)
                self.assertEqual([lead.run for lead in catalog.leads], [1, 2])
                self.assertEqual([(c.runs, c.caution) for c in catalog.claims.values()], [([1, 2], "")] * 2)
                self.assertEqual(sign.call_count, sum(unique.values()) * n)

    def test_only_verified_records_supply_eligible_cards_to_the_review_queue(self):
        folder = self.history("cards")
        sample, = read(folder / "all_screened_records.json")
        abstract = dict(source_kind="verified_abstract", eligible=True)
        pdf = dict(source_kind="pdf_results", eligible=True)
        rows = [
            dict(sample, evidence=[pdf]),
            dict(sample, identity_status="verified", evidence=[pdf, abstract]),
            dict(sample, identity_status="verified", evidence=[dict(pdf, eligible=False), abstract]),
            dict(sample, evidence=[pdf, abstract]),
            dict(sample, identity_status="verified", evidence=[]),
        ]
        manifest = read(folder / "run_manifest.json")
        for name in ("literature_records.json", "all_screened_records.json"):
            manifest["record_files_sha256"][name] = checksum(save(folder / name, rows))
        manifest["counts"].update(deduplicated=len(rows), retained=len(rows))
        save(folder / "run_manifest.json", manifest)
        with patch.object(synthesis_sources, "_step", wraps=synthesis_sources._step) as step:
            catalog = load_catalog([folder])
        self.assertEqual([lead.step for lead in catalog.leads],
                         ["verify", "review_pdf", "review_abstract", "verify", "no_evidence"])
        self.assertEqual([dict(call.args[2]) for call in step.call_args_list],
                         [{}, {"pdf_results": 1, "verified_abstract": 1}, {"verified_abstract": 1}, {}, {}])
        self.assertFalse(catalog.claims)

    def test_pending_screen_copies_keep_each_run_and_validate_both_files(self):
        first = self.history("first", source_notices=[
            dict(source="crossref", relation="update-to", type="retraction", doi=DOI)
        ])
        second = shutil.copytree(first, self.root / "second")
        third = shutil.copytree(first, self.root / "third")
        manifest = read(second / "run_manifest.json")
        manifest["input"] = {"status": "partial"}
        save(second / "run_manifest.json", manifest)
        copies = [first, second, third]
        for details in (True, False):
            with (self.subTest(details=details),
                  patch.object(outputs, "read_bounded", wraps=outputs.read_bounded) as check,
                  patch.object(outputs, "loads", wraps=outputs.loads) as decode):
                catalog = load_catalog(copies, reading_details=details)
                files = ("literature_records.json", "all_screened_records.json")
                expected = [run / f for run in copies for f in files]
                self.assertEqual([call.args[0] for call in check.call_args_list], expected)
                decoded = [call.args[0] for call in decode.call_args_list]
                self.assertEqual(decoded, [p.read_bytes() for p in expected[:2]])
                self.assertEqual(catalog.partial_runs, {2})
                self.assertEqual([(p.run, p.number, p.candidate) for p in catalog.leads],
                                 [(1, 1, None), (2, 1, None), (3, 1, None)])
                self.assertEqual(catalog.leads[0].title, "Synthetic paper" if details else "")
                self.assertEqual(len({id(p) for p in catalog.leads}), 3)
        self.assert_held(*copies)

    def test_pending_screen_requires_current_total_bytes_and_strict_count(self):
        first = self.history("one")
        second = shutil.copytree(first, self.root / "two")
        path = second / "all_screened_records.json"
        other = second / "run_manifest.json"
        for count in (True, 0, 1.0):
            manifest = read(first / other.name)
            manifest["counts"]["deduplicated"] = count
            save(other, manifest)
            with self.subTest(count=count), self.assertRaisesRegex(ValueError, "第 2 批.*条数"):
                load_catalog([first, second])
        shutil.copyfile(first / other.name, other)
        original = path.read_bytes()
        changed = original.replace(b"Synthetic paper", b"Synthetic Paper")
        self.assertNotEqual(original, changed)
        self.assertEqual(len(original), len(changed))
        path.write_bytes(changed)
        with self.assertRaisesRegex(ValueError, "第 2 批.*清单不一致"):
            load_catalog([first, second])

    def test_pending_screen_cannot_be_reused_for_a_different_topic(self):
        from litsearch.topics import keyword_topic

        first = self.history("one")
        second = shutil.copytree(first, self.root / "two")
        manifest = read(second / "run_manifest.json")
        topic = keyword_topic(["independent validation"])
        manifest.update(topic_hash=topic.fingerprint, topic=topic.to_dict())
        save(second / "topic_snapshot.json", manifest["topic"])
        save(second / "run_manifest.json", manifest)
        with self.assertRaisesRegex(ValueError, "第 2 批.*总表第 1 条.*课题不同"):
            load_catalog([first, second])

    def test_repeated_quantity_holds_still_report_both_batches(self):
        first = self.history("questionable", doi=DOI, review_status="blocked_quantity")
        second = shutil.copytree(first, self.root / "also-questionable")
        for files, label in (([self.source, first, second], "第 2、3 批"),
                             ([first, second, self.source], "第 1、2 批")):
            catalog = load_catalog(files)
            self.assertEqual(len(catalog.claims), 2)
            for claim in catalog.claims.values():
                self.assertIn(label, claim.caution)
                self.assertIn("review_claim_checks.csv", claim.caution)

    def test_verified_rows_and_changed_candidate_lists_replay_the_full_screen(self):
        first = self.history("verified", identity_status="verified")
        second = shutil.copytree(first, self.root / "verified-again")
        with patch.object(outputs, "loads", wraps=outputs.loads) as decode:
            load_catalog([first, second])
            body = (first / "all_screened_records.json").read_bytes()
            self.assertEqual(sum(call.args[0] == body for call in decode.call_args_list), 2)
        unverified = self.history("unverified")
        changed = shutil.copytree(unverified, self.root / "now-retained")
        name = "literature_records.json"
        shutil.copyfile(changed / "all_screened_records.json", changed / name)
        manifest = read(changed / "run_manifest.json")
        manifest["counts"]["retained"] = 1
        manifest["record_files_sha256"][name] = checksum(changed / name)
        save(changed / "run_manifest.json", manifest)
        for order, expected in (([unverified, changed], [None, 1]), ([changed, unverified], [1, None])):
            self.assertEqual([lead.candidate for lead in load_catalog(order).leads], expected)

    def test_intervening_notice_reaches_both_copies_of_pending_leads(self):
        first = self.history("one", doi=DOI)
        later = shutil.copytree(first, self.root / "two")
        notice = self.history("warning", source_notices=[
            dict(source="crossref", relation="update-to", type="retraction", doi=DOI)
        ])
        body = (first / "all_screened_records.json").read_bytes()
        for runs in ([first, notice, later], [later, notice, first]):
            with self.subTest(first=runs[0].name):
                with patch.object(outputs, "loads", wraps=outputs.loads) as decode:
                    catalog = load_catalog(runs)
                    self.assertEqual(sum(call.args[0] == body for call in decode.call_args_list), 1)
                left, _, right = catalog.leads
                self.assertEqual((left.run, right.run), (1, 3))
                self.assertEqual(left.caution, right.caution)
                self.assertIn("更新通知", right.caution)

    def test_repeated_candidates_require_the_current_bytes_and_integer_count(self):
        first = self.history("one")
        name = "literature_records.json"
        manifest = read(first / "run_manifest.json")
        shutil.copyfile(first / "all_screened_records.json", first / name)
        manifest["record_files_sha256"][name] = checksum(first / name)
        manifest["counts"]["retained"] = 1
        save(first / "run_manifest.json", manifest)
        second = shutil.copytree(first, self.root / "duplicate")
        self.assertEqual([lead.candidate for lead in load_catalog([first, second]).leads], [1, 1])

        manifest["counts"]["retained"] = True
        save(second / "run_manifest.json", manifest)
        with self.assertRaisesRegex(ValueError, "第 2 批.*条数"):
            load_catalog([first, second])
        shutil.copyfile(first / "run_manifest.json", second / "run_manifest.json")
        path = second / name
        snapshot = path.read_bytes()
        changed = snapshot.replace(b"Synthetic paper", b"Synthetic Paper")
        self.assertNotEqual(changed, snapshot)
        self.assertEqual(len(changed), len(snapshot))
        path.write_bytes(changed)
        with self.assertRaisesRegex(ValueError, "第 2 批.*清单不一致"):
            load_catalog([first, second])

    def test_matching_candidates_follow_each_screens_current_positions(self):
        first = self.history("left")
        row, = read(first / "all_screened_records.json")
        extra = dict(row, title="Additional screen entry", doi="10.1234/extra")
        second = shutil.copytree(first, self.root / "right")
        for folder, entries in ((first, [row, extra]), (second, [extra, row])):
            manifest = read(folder / "run_manifest.json")
            manifest["counts"].update(retained=1, deduplicated=2)
            for name, data in (("all_screened_records.json", entries), ("literature_records.json", [row])):
                manifest["record_files_sha256"][name] = checksum(save(folder / name, data))
            save(folder / "run_manifest.json", manifest)
        catalog = load_catalog([first, second])
        self.assertEqual([(lead.run, lead.number, lead.candidate) for lead in catalog.leads],
                         [(1, 1, 1), (1, 2, None), (2, 1, None), (2, 2, 1)])

    def test_validation_failure_identifies_the_batch_without_changing_the_reason(self):
        bad = shutil.copytree(self.source, self.root / "invalid")
        path = bad / "review_ready.json"
        save(path, [])
        with self.assertRaises(ValueError) as single:
            load_catalog([bad])
        reason = "review_ready.json 与运行时校验值不一致"
        self.assertEqual(str(single.exception), reason)
        for folders, batch in (([bad, self.source], 1), ([self.source, bad], 2)):
            with self.subTest(batch=batch):
                with self.assertRaises(ValueError) as failure:
                    load_catalog(folders)
                self.assertEqual(str(failure.exception), f"第 {batch} 批未通过校验。{reason}")

    def test_batch_hint_keeps_the_record_number_and_points_to_the_first_failure(self):
        bad = self.history(topic_hash="other")
        later = self.root / "missing"
        with self.assertRaisesRegex(ValueError, "第 2 批.*总表第 1 条"):
            load_catalog([self.source, bad, later])
        with self.assertRaises(FileNotFoundError):
            load_catalog([self.source, later, bad])

    def test_matching_manifest_never_bypasses_a_second_read_or_count(self):
        other = shutil.copytree(self.source, self.root / "copy")
        for file, field in (("all_screened_records.json", "deduplicated"), ("literature_records.json", "retained")):
            with self.subTest(file=file):
                save(other / file, [])
                with self.assertRaisesRegex(ValueError, "运行清单不一致"):
                    load_catalog([self.source, other])
                shutil.copyfile(self.source / file, other / file)
                manifest = read(self.source / "run_manifest.json")
                manifest["counts"][field] += 1
                save(other / "run_manifest.json", manifest)
                with self.assertRaisesRegex(ValueError, "条数"):
                    load_catalog([self.source, other])
                shutil.copyfile(self.source / "run_manifest.json", other / "run_manifest.json")

    def test_same_identifiers_do_not_hide_changed_candidate_content(self):
        other = shutil.copytree(self.source, self.root / "copy")
        path = other / "literature_records.json"
        rows = read(path)
        rows[0]["title"] += " (revised)"
        manifest = read(other / "run_manifest.json")
        manifest["record_files_sha256"][path.name] = checksum(save(path, rows))
        save(other / "run_manifest.json", manifest)
        for order in ([self.source, other], [other, self.source]):
            with self.assertRaisesRegex(ValueError, "无法逐条对应"):
                load_catalog(order)

    def test_crossref_notice_from_screened_out_row_blocks_draft_link(self):
        link = dict(source="crossref", relation="update-to", type="retraction", doi=DOI)
        history = self.history(source_notices=[link])
        self.assertFalse(load_catalog([history]).claims)
        catalog = self.assert_held(history)
        self.assertTrue(all("更新通知" in c.caution for c in catalog.claims.values()))

    def test_incoming_link_and_unmatched_lookup_do_not_propagate(self):
        incoming = dict(source="crossref", relation="updated-by", type="correction", doi=DOI)
        check = dict(source="crossref", status="matched", remote_doi="10.1234/unrelated",
                     publication_links=[dict(type="correction", doi=DOI)])
        history = self.history(source_notices=[incoming], identity_checks=[check])
        catalog = load_catalog([self.source, history])
        self.assertEqual(len(catalog.claims), 2)
        self.assertFalse(any(c.caution for c in catalog.claims.values()))

    def test_verified_mapping_connects_pubmed_notice_without_promoting_alias(self):
        link = dict(source="pubmed", type="retraction of", pmid="123")
        history = self.history(source_notices=[link])
        check = dict(source="europepmc", status="matched", remote_doi=DOI, remote_pmid="123")
        bridge = self.history("bridge", doi=DOI, identity_status="verified", identity_checks=[check])
        catalog = self.assert_held(history, bridge)
        self.assertTrue(all(not c.paper["pmid"] for c in catalog.claims.values()))
        unverified = self.history("unverified", doi=DOI, pmid="123", identity_status="unverified")
        alone = load_catalog([history, self.source, unverified])
        self.assertFalse(any(c.caution for c in alone.claims.values()))

    def test_conflicting_verified_mapping_and_screened_out_label(self):
        a = self.history("a", doi=DOI, pmid="123", identity_status="verified")
        b = self.history("b", doi=DOI, pmid="456", identity_status="verified")
        self.assert_held(a, b)
        self.assert_held(self.history(doi=DOI, title="RETRACTED: Machine learning validation example"))

    def test_conflict_and_withdrawal_in_checks_cannot_be_overridden_by_status(self):
        for i, check in enumerate([dict(status="conflict"), dict(status="matched", retracted_flag=True)]):
            self.assert_held(self.history(str(i), doi=DOI, identity_status="verified", identity_checks=[check]))

    def test_empty_review_does_not_authorize_stale_approval(self):
        history = self.history(review_status="approved", identity_status="verified")
        with self.assertRaises(ValueError):
            load_catalog([history])

    def test_replay_of_an_old_numeric_claim_locates_the_batch_and_paper(self):
        old = shutil.copytree(self.source, self.root / "prior")
        path = old / "review_ready.json"
        reviewed = read(path)
        claim = reviewed[0]["claims"][1]
        claim["text"] = claim["text"].replace("82.1", "92.1")
        claim["context"]["value"] = "92.1"
        claim.pop("quantity_check")
        claim.pop("claim_id")
        before = checksum(save(path, reviewed))

        # A changed file must still fail its checksum before any numerical advice.
        with self.assertRaisesRegex(ValueError, "校验值不一致"):
            load_catalog([self.source, old])
        manifest = read(old / "run_manifest.json")
        manifest["reference_exports"]["sha256"][path.name] = before
        save(old / "run_manifest.json", manifest)
        for folders, batch in (([self.source, old], 2), ([old, self.source], 1), ([old], 1)):
            with self.subTest(batch=batch, size=len(folders)):
                with self.assertRaises(ValueError) as raised:
                    load_catalog(folders)
                message = str(raised.exception)
                self.assertIn(f"第 {batch} 批有 1 篇", message)
                self.assertEqual(message.count(f"第 {batch} 批"), 1)
                self.assertIn("review_ready.json 第 1 篇", message)
                self.assertIn("数值或归属", message)
                self.assertIn("新目录的 review_claim_checks.csv", message)
                self.assertEqual(checksum(path), before)

    def test_replay_upgrades_missing_derived_fields_but_rejects_substituted_ids(self):
        history = shutil.copytree(self.source, self.root / "legacy")
        manifest = read(history / "run_manifest.json")
        reviewed = read(history / "review_ready.json")
        expected = list(load_catalog([self.source]).claims)

        def rewrite():
            path = save(history / "review_ready.json", reviewed)
            manifest["reference_exports"]["sha256"][path.name] = checksum(path)
            save(history / "run_manifest.json", manifest)
            return checksum(path)

        for row in reviewed[0]["claims"]:
            row.pop("claim_id")
            row.pop("quantity_check", None)
        before = rewrite()
        upgraded = load_catalog([history, self.source])
        self.assertEqual(list(upgraded.claims), expected)
        self.assertTrue(all(c.runs == [1, 2] and not c.caution for c in upgraded.claims.values()))
        self.assertEqual(checksum(history / "review_ready.json"), before)
        reviewed[0]["claims"][0]["claim_id"] = "f" * 24
        rewrite()
        with self.assertRaises(ValueError):
            load_catalog([history])

    def test_approved_paper_must_remain_in_retained_rows(self):
        history = shutil.copytree(self.source, self.root / "unretained")
        manifest = read(history / "run_manifest.json")
        path = history / "literature_records.json"
        kept = [r for r in read(path) if r["review_status"] != "approved"]
        manifest["counts"]["retained"] = len(kept)
        manifest["record_files_sha256"][path.name] = checksum(save(path, kept))
        save(history / "run_manifest.json", manifest)
        with self.assertRaises(ValueError):
            load_catalog([history])

    def test_positional_catalog_preserves_pre_lead_arguments(self):
        catalog = Catalog({}, [{"approved": 0}], [])
        self.assertEqual(catalog.claims, {})
        self.assertEqual(catalog.runs, [{"approved": 0}])
        self.assertEqual(catalog.leads, [])
