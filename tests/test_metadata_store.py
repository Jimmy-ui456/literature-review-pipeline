"""Offline contention, isolation, bounded cache and registry input regressions."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

from litsearch.models import Record
from litsearch.net import HttpClient, NetworkError, Response
from litsearch.verification import EPMC_SEARCH, MetadataStore, verify_record

URL = "https://example.org/synthetic"
DOI = "10.1234/sensor"
UPDATES = "https://api.crossref.org/works?filter=updates%3A10.1234%2Fsensor&rows=100"
NO_UPDATES = {"message": {"total-results": 0, "items": []}}
BAD_COUNT = {"message": {"total-results": "invalid", "items": []}}
RETRACTION = {"DOI": "10.1234/notice", "update-to": [{"DOI": DOI, "type": "retraction"}]}


class MetadataStoreTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_concurrent_gets_use_one_request_and_return_independent_values(self):
        start = Barrier(4, timeout=10)
        client = Mock()
        client.get_json.return_value = {"message": {"items": [{"DOI": "10.1234/test"}]}}
        store = MetadataStore(self.root, client)

        def query(_):
            start.wait()
            return store.get(URL)

        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(query, range(4)))
        client.get_json.assert_called_once_with(URL)
        self.assertTrue(all(item == results[0] for item in results))
        results[0][0]["message"]["items"].clear()
        results[0][1]["sha256"] = "changed"
        self.assertEqual(len(results[1][0]["message"]["items"]), 1)
        self.assertEqual(store.get(URL), results[1])
        self.assertEqual(MetadataStore(self.root, None, offline=True).get(URL), results[1])
        self.assertEqual(len(list(self.root.iterdir())), 1)
        stats = store.stats()
        self.assertEqual(stats["network"], 1)
        self.assertEqual(stats["memory_hits"] + stats["coalesced"], 4)

    def test_unrelated_urls_do_not_serialize_behind_a_global_network_lock(self):
        both = Barrier(2, timeout=5)

        def get(url):
            both.wait()
            return {"id": url}

        client = Mock()
        client.get_json.side_effect = get
        store = MetadataStore(self.root, client)
        with ThreadPoolExecutor(max_workers=2) as executor:
            result = list(executor.map(store.get, [URL, URL + "/two"]))
        self.assertEqual([r[0]["id"] for r in result], [URL, URL + "/two"])

    def test_failed_owner_releases_the_request_for_a_retry(self):
        client = Mock()
        client.get_json.side_effect = [NetworkError("synthetic failure"), {"id": "recovered"}]
        store = MetadataStore(self.root, client)
        with self.assertRaises(NetworkError):
            store.get(URL)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(store.get(URL)[0], {"id": "recovered"})
        self.assertEqual(store.stats()["network"], 2)

    def test_memory_and_entry_limits_evict_without_losing_refresh_or_forcing_redownload(self):
        client = Mock()
        client.get_json.return_value = {"generation": "old"}
        MetadataStore(self.root, client).get(URL)
        client.get_json.side_effect = lambda url: {"source": url, "generation": "current", "data": "x" * 100}
        for capacity in (0, 300):
            with self.subTest(capacity=capacity):
                store = MetadataStore(self.root, client, refresh=True, memory_bytes=capacity)
                for url in (URL, URL + "/two", URL + "/three", URL):
                    data, _ = store.get(url)
                    self.assertEqual(data["generation"], "current")
                    self.assertEqual(data["source"], url)
                self.assertLessEqual(store.stats()["memory_bytes"], capacity)
                self.assertEqual(store.stats()["network"], 3)
                self.assertEqual(store.stats()["disk_hits"], 1)
        with self.assertRaises(ValueError):
            MetadataStore(self.root, client, memory_bytes=-1)

    def test_refresh_does_not_accept_an_earlier_snapshot_replaced_after_eviction(self):
        client = Mock()
        client.get_json.side_effect = [{"value": 1}, {"value": 2}, {"value": 3}]
        MetadataStore(self.root, client).get(URL)
        path, = self.root.glob("*.json")
        old = path.read_bytes()
        store = MetadataStore(self.root, client, refresh=True, memory_bytes=0)
        self.assertEqual(store.get(URL)[0], {"value": 2})
        path.write_bytes(old)
        self.assertEqual(store.get(URL)[0], {"value": 3})

    def test_cache_rechecks_age_and_rejects_duplicate_fields_even_if_last_value_matches(self):
        client = Mock()
        client.get_json.return_value = {"n": 1}
        store = MetadataStore(self.root, client)
        store.get(URL)
        path, = self.root.glob("*.json")
        original = path.read_text(encoding="utf-8")
        path.write_text('{"data": {}, ' + original.lstrip()[1:], encoding="utf-8")
        with self.assertRaises(NetworkError):
            MetadataStore(self.root, None, offline=True).get(URL)
        path.write_text(original, encoding="utf-8")
        future = datetime.now(timezone.utc) + timedelta(days=8)
        store.offline = True
        with patch("litsearch.verification.datetime", wraps=datetime) as clock:
            clock.now.return_value = future
            with self.assertRaises(NetworkError):
                store.get(URL)

    def test_registry_json_never_accepts_last_wins_counts_or_nonfinite_literals(self):
        client = HttpClient(email="", retries=0)
        for body in (b'{"message":{"total-results":1,"total-results":0,"items":[]}}',
                     b'{"count":NaN}', b'{"count":Infinity}', b'{"count":1e9999}',
                     b'{"title":"\\ud800"}', b'{"notes":' + b"[" * 2000 + b"]" * 2000 + b'}'):
            with self.subTest(body=body[:40]), patch.object(client, "request",
                    return_value=Response(body, "application/json", URL, 200)):
                with self.assertRaises(NetworkError):
                    client.get_json(URL)
        with patch.object(client, "request", return_value=Response(
                b'{"title":"\\ud83d\\udcd6","scale":1.25}', "application/json", URL, 200)):
            self.assertEqual(client.get_json(URL), {"title": "📖", "scale": 1.25})

    def test_registry_depth_limit_counts_containers_not_character_encoding(self):
        client = HttpClient(email="", retries=0)
        for escaped in (True, False):
            value = json.dumps("𝒫", ensure_ascii=escaped).encode()
            for count in (127, 128):
                body = b'{"v":' + b"[" * count + value + b"]" * count + b'}'
                with patch.object(client, "request", return_value=Response(body, "application/json", URL, 200)):
                    if count == 127:
                        self.assertEqual(client.get_json(URL), json.loads(body))
                    else:
                        with self.assertRaises(NetworkError):
                            client.get_json(URL)

    def test_online_rerun_repairs_only_an_empty_failed_check_and_preserves_original(self):
        work = {"message": {"title": ["Optical sensors"], "DOI": DOI}}
        empty = {"hitCount": 0, "resultList": {"result": []}}
        for index, source, broken, replacement, expected in (
                (0, "crossref", {"status": "error", "message": "busy"}, work, "verified"),
                (1, "crossref_updates", BAD_COUNT, {"message": {"total-results": 1, "items": [RETRACTION]}}, "retracted"),
                (2, "europepmc", {**empty, "errorCode": "timeout"}, empty, "verified")):
            with self.subTest(source=source):
                folder = self.root / source
                client = Mock()
                first = [work, NO_UPDATES, empty]
                first[index] = broken
                client.get_json.side_effect = [*first, replacement]
                record = Record(title="Optical sensors", doi=DOI)
                verify_record(record, MetadataStore(folder, client))
                status = record.identity_status
                self.assertIn(status, ("verified_updates_unknown", "unverified"))
                before = record.identity_checks[index]
                self.assertEqual(before["status"], "unavailable")
                url = client.get_json.call_args_list[index].args[0]
                verify_record(record, MetadataStore(folder, client, offline=True))
                self.assertEqual(record.identity_status, status)
                self.assertEqual(client.get_json.call_count, 3)
                store = MetadataStore(folder, client)
                verify_record(record, store)
                self.assertEqual(record.identity_status, expected)
                self.assertEqual(client.get_json.call_count, 4)
                client.get_json.assert_called_with(url)
                self.assertEqual(store.stats()["incomplete_rechecks"], 1)
                self.assertEqual(store.stats()["disk_hits"], 2)
                archive, = (folder / "incomplete").glob("*.json")
                snapshot = json.loads(archive.read_bytes())
                self.assertEqual(snapshot["data"], broken)
                for field in ("url", "fetched_at_utc", "sha256"):
                    self.assertEqual(snapshot[field], before[field])
                verify_record(record, MetadataStore(folder, client))
                self.assertEqual(record.identity_status, expected)
                self.assertEqual(client.get_json.call_count, 4)

    def test_recheck_is_once_per_run_even_without_memory_and_under_contention(self):
        client = Mock()
        client.get_json.return_value = BAD_COUNT
        for run in (1, 2):
            store = MetadataStore(self.root, client, memory_bytes=0)
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(store.get, [UPDATES] * 12))
            self.assertEqual(client.get_json.call_count, run)
            self.assertTrue(all(data == BAD_COUNT for data, _ in results))
            self.assertEqual(store.stats()["incomplete_rechecks"], run - 1)
            if run == 1:
                first = results[0]
            else:
                self.assertTrue(all(result == first for result in results))
                self.assertFalse((self.root / "incomplete").exists())

    def test_new_failure_does_not_erase_the_last_snapshot_or_spin(self):
        client = Mock()
        client.get_json.side_effect = [BAD_COUNT, NetworkError("temporary failure")]
        before = MetadataStore(self.root, client).get(UPDATES)
        store = MetadataStore(self.root, client)
        with self.assertRaises(NetworkError):
            store.get(UPDATES)
        self.assertEqual(store.get(UPDATES), before)
        self.assertEqual(MetadataStore(self.root, None).get(UPDATES), before)
        self.assertEqual(client.get_json.call_count, 2)

    def test_nested_errors_only_retry_empty_identity_snapshots(self):
        work = "https://api.crossref.org/works/10.1234%2Fsensor"
        epmc = EPMC_SEARCH + "query=DOI%3A%22example%22&format=json&resultType=core&pageSize=100"
        for i, (url, broken, valid) in enumerate((
            (work, {"message": {"errorMessage": "busy"}}, {"message": {"DOI": DOI, "title": ["Test"]}}),
            (UPDATES, {"message": {**NO_UPDATES["message"], "errors": ["busy"]}}, NO_UPDATES),
            (epmc, {"hitCount": 0, "resultList": {"result": [], "status": "failed"}},
             {"hitCount": 0, "resultList": {"result": []}}),
        )):
            with self.subTest(url=url):
                root = self.root / str(i)
                client = Mock()
                client.get_json.side_effect = [broken, valid]
                self.assertEqual(MetadataStore(root, client).get(url)[0], broken)
                self.assertEqual(MetadataStore(root, None, offline=True).get(url)[0], broken)
                retry = MetadataStore(root, client)
                self.assertEqual(retry.get(url)[0], valid)
                self.assertEqual(retry.stats()["incomplete_rechecks"], 1)
                self.assertEqual(MetadataStore(root, client).get(url)[0], valid)
                self.assertEqual(client.get_json.call_count, 2)

    def test_repair_never_replaces_nonempty_notices_or_search_pages(self):
        client = Mock()
        cases = {
            UPDATES: {"message": {"total-results": "invalid", "items": [RETRACTION]}},
            UPDATES.replace("sensor", "outer"): {"items": [RETRACTION], **NO_UPDATES},
            UPDATES.replace("sensor", "inner"): {"message": {"updated-by": [RETRACTION], "error": "busy"}},
            "https://api.crossref.org/works/10.1234%2Fother": {"message": {"DOI": DOI, "error": "busy"}},
            EPMC_SEARCH + "query=EXT_ID%3A42&format=json&resultType=core&pageSize=100":
                {"hitCount": 0, "resultList": {"result": [], "commentCorrectionList": [{"type": "retraction"}]}},
            "https://api.crossref.org/works/10.1234%2Fsensor": {"message": {"updated-by": [RETRACTION]}},
            EPMC_SEARCH + "query=DOI%3A%22example%22&format=json&resultType=core&pageSize=100":
                {"hitCount": "invalid", "resultList": {"result": [{"id": "3"}]}},
            EPMC_SEARCH + "query=optical&pageSize=12&cursorMark=%2A": {"error": "busy"},
            URL: BAD_COUNT,
        }
        client.get_json.side_effect = cases.__getitem__
        for _ in range(2):
            store = MetadataStore(self.root, client)
            for url, data in cases.items():
                self.assertEqual(store.get(url)[0], data)
        self.assertEqual(client.get_json.call_count, len(cases))
