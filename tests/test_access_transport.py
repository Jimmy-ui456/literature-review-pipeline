"""Only approved public file hosts may be contacted for a reading copy."""
from __future__ import annotations

import http.client
import unittest
import urllib.request
from io import BytesIO
from threading import Event
from unittest.mock import Mock, patch

from litsearch.access_index import alex_url
from litsearch.access_sources import converter_url, europe_query, oai_url, versions_url
from litsearch.access_transport import ReadingClient, reading_redirect
from litsearch.net import HttpClient, NetworkError, Response

PLOS = "https://journals.plos.org/plosone/article/file?id=10.1371/journal.pone.0000012&type=manuscript"
FILE = "https://plos-corpus-prod.storage.googleapis.com/10.1371/journal.pone.0000012/1/pone.0000012.xml"
MDPI = "https://www.mdpi.com/2071-1050/14/23/16235/pdf?version=1670244741"
MDPI_FILE = "https://mdpi-res.com/d_attachment/sustainability/sustainability-14-16235/article_deploy/sustainability-14-16235.pdf"
OJS = "https://innovareacademics.in/journals/index.php/ijap/article/download/37586/22017"
OJS_FILE = "https://journals.innovareacademics.in/index.php/ijap/article/download/37586/22017"
S3 = "https://pmc-oa-opendata.s3.amazonaws.com/PMC123.1/PMC123.1.pdf"


class TransportTests(unittest.TestCase):
    def test_narrow_public_redirects_only(self):
        for old, new in ((PLOS, FILE), (MDPI, MDPI_FILE), (OJS, OJS_FILE)):
            with self.subTest(source=old):
                self.assertTrue(reading_redirect(old, new))
                self.assertTrue(reading_redirect(old, new + "?signed=value"))
                for bad in (new.replace("https:", "http:"), new.replace("://", "://user:secret@"),
                            new.replace(".com/", ".com.evil.net/").replace(".in/", ".in.evil.net/"),
                            new.replace("://", "://localhost/"), new + ".html", new + "#fragment",
                            new + "/../index", "https://example.org/" + new, S3):
                    self.assertFalse(reading_redirect(old, bad))
        for original, target in ((PLOS, FILE.replace("0012", "0013")), (PLOS, FILE.replace(".xml", ".pdf")),
                                 (MDPI, MDPI_FILE.replace("16235", "16236")), (OJS, OJS_FILE + "1"),
                                 (FILE, FILE), (S3, FILE), (PLOS, "https://[invalid"),
                                 ("https://link.springer.com/content/pdf/10.1007/book.pdf",
                                  "https://idp.springer.com/authorize?token=x")):
            self.assertFalse(reading_redirect(original, target))

    def test_redirect_hook_blocks_before_endpoint_and_counts_approved_redirects(self):
        client = ReadingClient()
        handler, = [h for h in client.opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)]
        req = urllib.request.Request(PLOS)
        with self.assertRaises(NetworkError) as caught:
            handler.redirect_request(req, None, 302, "", {}, "https://other.example/login?private=data")
        self.assertEqual(caught.exception.category, "redirect_blocked")
        self.assertNotIn("private", str(caught.exception))
        self.assertEqual(client.request_count, 0)
        self.assertEqual(handler.redirect_request(req, None, 302, "", {}, FILE).full_url, FILE)
        self.assertEqual(client.request_count, 1)
        for options in ({"allow_redirects": False}, {"opener": object()}):
            with self.assertRaises(ValueError):
                HttpClient(email="", redirect_policy=reading_redirect, **options)

    def test_approved_redirect_does_not_drain_unbounded_body(self):
        client = ReadingClient()
        handler, = [h for h in client.opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)]
        req = urllib.request.Request(PLOS)
        req.timeout = 15
        response = http.client.HTTPResponse(Mock())
        body = response.fp
        body.read.side_effect = AssertionError("redirect body must never be drained")
        with patch.object(handler.parent, "open", return_value="ok") as send:
            self.assertEqual(handler.http_error_302(req, response, 302, "", {"location": FILE}), "ok")
            self.assertEqual(send.call_args.args[0].full_url, FILE)
        self.assertTrue(response.isclosed())
        body.close.assert_called_once()

    def test_only_one_complete_lookup_of_a_supported_kind_per_request(self):
        client = ReadingClient()
        key = "10.5555/alpha(1)"
        valid = (alex_url(key), alex_url("10.5555/α?x#digit"), converter_url(key),
                 europe_query(key), oai_url("PMC42"), versions_url("PMC42"))
        with patch.object(HttpClient, "request", return_value=Response(b"{}", "application/json", valid[0], 200)) as send, \
                patch.object(client.cancelled, "wait", return_value=False):
            for url in valid:
                client.request(url)
            for url in [v + "&email=private" for v in valid] + [
                alex_url(key).split("?")[0], alex_url(key).replace("alpha", "%2E%2E/alpha"),
                converter_url(key).replace("alpha", "alpha%2C10.2345%2Fbeta"), converter_url(key) + "&ids=PMC1",
                europe_query(key).replace("pageSize=2", "pageSize=200"), europe_query(key).replace("DOI", "TITLE"),
                oai_url("PMC42").replace("GetRecord", "ListRecords"), versions_url("PMC42").replace("PMC42", "x"),
                oai_url("PMC42") + "#", PLOS + "&type=printable", S3 + "?", S3 + "#",
                "https://www.ebi.ac.uk/europepmc/webservices/rest/search?query=all",
            ]:
                with self.subTest(url=url):
                    with self.assertRaises(NetworkError) as caught:
                        client.request(url)
                    self.assertEqual(caught.exception.category, "outside_selection")
            self.assertEqual(send.call_count, len(valid))
            self.assertEqual(client.request_count, len(valid))

    def test_cancellation_at_eof_wins_over_a_complete_transfer(self):
        client = ReadingClient()
        stream = Mock(headers={})
        stream.read1.side_effect = lambda _: client.cancelled.set() or b""
        with self.assertRaises(NetworkError) as caught:
            client._read_bounded(stream, 20)
        self.assertEqual(caught.exception.category, "cancelled")

    def test_request_limit_and_cancellation_bound_the_actual_connections(self):
        stop = Event()
        client = ReadingClient(stop)
        with patch.object(HttpClient, "request", return_value=Response(b"ok", "", S3, 200)) as send:
            with patch.object(stop, "wait", return_value=False):
                for _ in range(12):
                    client.request(S3)
                with self.assertRaises(NetworkError) as caught:
                    client.request(S3)
                self.assertEqual(caught.exception.category, "request_limit")
                self.assertEqual(send.call_count, 12)
            client.begin_record()
            stop.set()
            with self.assertRaises(NetworkError) as caught:
                client.request(PLOS)
            self.assertEqual(caught.exception.category, "cancelled")
            self.assertEqual(send.call_count, 12)

    def test_pauses_only_failing_platform_and_keeps_pause_between_records(self):
        for status, limit in ((429, 1), (403, 1), (401, 1), (503, 3)):
            with self.subTest(status=status):
                client = ReadingClient()
                with patch.object(HttpClient, "request", side_effect=NetworkError("error", status=status)) as send:
                    with patch.object(client.cancelled, "wait", return_value=False):
                        for _ in range(limit):
                            with self.assertRaises(NetworkError):
                                client.request(S3)
                        client.begin_record()
                        with self.assertRaises(NetworkError) as caught:
                            client.request(S3)
                        self.assertEqual(caught.exception.category, "provider_paused")
                        self.assertEqual(send.call_count, limit)
                        with self.assertRaises(NetworkError):
                            client.request(PLOS)
                        self.assertEqual(send.call_count, limit + 1)

    def test_no_arbitrary_urls_or_request_bodies(self):
        client = ReadingClient()
        with patch.object(HttpClient, "request") as send:
            for other in ["https://evil.example/1", "http://www.ebi.ac.uk/1", "https://pmc.ncbi.nlm.nih.gov/articles/PMC123/",
                          "https://u:p@www.ebi.ac.uk/secret", "file:///notes.txt"]:
                with self.assertRaises(NetworkError):
                    client.request(other)
            with self.assertRaises(NetworkError):
                client.request(S3, data=b"unexpected")
            send.assert_not_called()

    def test_verification_page_with_200_pauses_site_before_next_paper(self):
        html = (b'<!DOCTYPE html><html><head><title>Download file</title>'
                b'<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script></head>'
                + b" " * 40000 + b"<p>Please confirm you are not a robot.</p></html>")
        client = ReadingClient()
        with patch.object(HttpClient, "request", return_value=Response(html, "text/html", MDPI, 200)) as send:
            for _ in range(2):
                client.begin_record()
                with self.assertRaises(NetworkError) as caught:
                    client.request(MDPI)
                self.assertEqual(caught.exception.category, "provider_paused")
            send.assert_called_once()
            self.assertNotIn("pmc-oa-opendata.s3.amazonaws.com", client.paused)

    def test_mentions_and_optional_widgets_are_not_access_checks(self):
        for body in (b"<html><head><title>Research on CAPTCHA challenges</title></head></html>",
                     b"<html><head><script>turnstile</script></head><body>Article</body></html>",
                     b'%PDF-1.7 <html>challenges.cloudflare.com/turnstile/ not a robot'):
            client = ReadingClient()
            with patch.object(HttpClient, "request", return_value=Response(body, "", MDPI, 200)):
                self.assertEqual(client.request(MDPI).body, body)
            self.assertFalse(client.paused)

    def test_not_found_does_not_pause_a_service(self):
        stop = Mock(spec=Event)
        stop.is_set.return_value = stop.wait.return_value = False
        client = ReadingClient(stop)
        with patch.object(HttpClient, "request", side_effect=NetworkError("missing", status=404)) as get:
            for _ in range(4):
                with self.assertRaises(NetworkError):
                    client.request(S3)
        self.assertEqual(get.call_count, 4)
        self.assertEqual(stop.wait.call_count, 3)

    def test_transfer_feedback_is_throttled_and_does_not_claim_a_verified_file(self):
        for headers in ({"Content-Length": "5"}, {}):
            with self.subTest(headers=headers):
                notices = []
                client = ReadingClient(progress=notices.append)
                elapsed = [0.0]

                class Stream(BytesIO):
                    def read1(self, size):
                        elapsed[0] += 0.8
                        return super().read1(min(size, 1))

                stream = Stream(b"abcde")
                stream.headers = headers
                with patch("litsearch.access_transport.time.monotonic", side_effect=lambda: elapsed[0]):
                    self.assertEqual(client._read_bounded(stream, 5), b"abcde")
                self.assertEqual(len(notices), 2)
                self.assertIn("2 / 5 字节" if headers else "2 字节", notices[0])
                self.assertIn("4 / 5 字节" if headers else "4 字节", notices[1])
                self.assertTrue(all("尚未核对" in message and "100%" not in message for message in notices))

    def test_short_transfers_and_incorrect_lengths_never_announce_completion(self):
        notice = Mock()
        client = ReadingClient(progress=notice)
        stream = BytesIO(b"ab")
        stream.headers = {"Content-Length": "2"}
        self.assertEqual(client._read_bounded(stream, 2), b"ab")
        stream.seek(0)
        stream.headers = {"Content-Length": "5"}
        with self.assertRaises(NetworkError) as caught:
            client._read_bounded(stream, 5)
        self.assertEqual(caught.exception.category, "incomplete_response")
        notice.assert_not_called()

    def test_stop_from_transfer_notification_does_not_consume_another_chunk(self):
        stop = Event()
        client = ReadingClient(stop, progress=lambda _: stop.set())
        stream = BytesIO(b"x" * 100000)
        stream.headers = {"Content-Length": "100000"}
        with patch("litsearch.access_transport.time.monotonic", side_effect=[0, 0, 3]):
            with self.assertRaises(NetworkError) as caught:
                client._read_bounded(stream, 100000)
        self.assertEqual(caught.exception.category, "cancelled")
        self.assertEqual(stream.tell(), 65536)

    def test_user_can_stop_a_slow_file_between_chunks(self):
        client = ReadingClient()

        class SlowBody(BytesIO):
            headers = {"Content-Length": "150000"}

            def read1(self, size):
                client.cancelled.set()
                return super().read1(min(128, size))

        response = SlowBody(b"x" * 150000)
        with self.assertRaises(NetworkError) as caught:
            client._read_bounded(response, 200000)
        self.assertEqual(caught.exception.category, "cancelled")
        self.assertEqual(response.tell(), 128)

    def test_slow_body_has_a_time_budget_and_still_checks_length(self):
        client = ReadingClient()
        stream = BytesIO(b"1234")
        stream.headers = {"Content-Length": "5"}
        with self.assertRaises(NetworkError) as caught:
            client._read_bounded(stream, 8)
        self.assertEqual(caught.exception.category, "incomplete_response")
        stream.seek(0)
        with patch("litsearch.access_transport.time.monotonic", side_effect=[0.0, 1.0, 300.0]):
            with self.assertRaises(NetworkError) as caught:
                client._read_bounded(stream, 8)
        self.assertEqual(caught.exception.category, "timeout")
