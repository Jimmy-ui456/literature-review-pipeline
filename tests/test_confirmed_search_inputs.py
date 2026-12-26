"""Each saved search must contribute only the version that was inspected."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litsearch import discovery, public_search, search_collection
from scripts.run_synthetic_demo import network_blocked
from tests.test_discovery import FakeClient, article, crossref_article, crossref_page, page


class ConfirmedInputTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(network_blocked())
        self.enterContext(patch.object(public_search, "MIN_INTERVAL", 0))
        self.original = self.capture("light")
        self.updated = self.capture("optics")
        self.assertNotEqual(public_search.from_folder(self.original).index_hash,
                            public_search.from_folder(self.updated).index_hash)

    def capture(self, title):
        query = public_search.prepare("beta-camera", crossref=False)
        rows = [article("101", "Beta-camera for " + title, doi="10.1234/demo"),
                article("106", "β-camera applied", doi="10.1234/other")]
        with patch.object(public_search, "HttpClient", return_value=FakeClient(lambda _: page(rows=rows))):
            return public_search.run(query, self.parent, online=True).directory

    def refresh_after_inspection(self, *, restore=False):
        """Both versions have valid files, matching checksums and the same plan."""
        read = discovery._read_bytes
        reads = 0

        def refresh(path, *args, **kwargs):
            nonlocal reads
            if path.parent == self.original / "capture":
                if path.name == "responses.json":
                    reads += 1
                if reads >= 2 and not (restore and reads > 2):
                    path = self.updated / "capture" / path.name
            return read(path, *args, **kwargs)

        return patch.object(discovery, "_read_bytes", new=refresh)

    def test_collection_rejects_transient_change_even_when_the_final_check_sees_the_original(self):
        with self.refresh_after_inspection(restore=True), self.assertRaises(ValueError):
            search_collection.load([str(self.original), str(self.updated)])

    def test_no_source_or_spelling_request_after_the_reviewed_inputs_change(self):
        requests = (public_search.extra_sources(self.original).select(("crossref",)),
                    public_search.spellings(self.original).supplement(("β-camera",)))
        for request in requests:
            with self.subTest(request=type(request).__name__):
                client = FakeClient(lambda url: crossref_page([crossref_article("new", "Camera results")])
                                    if "crossref.org" in url else page(rows=[]))
                before = set(self.parent.iterdir())
                with patch.object(public_search, "HttpClient", return_value=client), self.refresh_after_inspection():
                    with self.assertRaises(ValueError):
                        public_search.run(request, self.parent, online=True)
                self.assertEqual(client.urls, [])
                self.assertEqual(set(self.parent.iterdir()), before)
