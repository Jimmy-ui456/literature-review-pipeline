from __future__ import annotations

import email.utils
import ipaddress
import http.client
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from .jsonio import loads

RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}

_dblp_lock = threading.Lock()
_dblp_next = 0.0


def _pace_dblp() -> None:
    """Space publication requests from all search windows in this process."""
    global _dblp_next
    with _dblp_lock:
        delay = _dblp_next - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        _dblp_next = time.monotonic() + 1.0


def registry_failed(data: dict) -> bool:
    """Crossref / Europe PMC can report a failure inside an HTTP 200 response."""
    return (any(data.get(key) for key in ("error", "errors", "errorCode", "errorMessage"))
            or data.get("status", "ok") not in ("ok", "success", 200, "200"))


def registry_page_failed(data: dict, container: str, field: str) -> bool:
    """Check service errors at each layer of a nested result page.

    The caller still validates count, shape and whether a zero page may
    omit its container. A second list outside the container is ambiguous.
    """
    if registry_failed(data) or field in data:
        return True
    wrapper = data.get(container)
    if not isinstance(wrapper, dict):
        return False
    rows = wrapper.get(field)
    return registry_failed(wrapper) or (isinstance(rows, list) and any(
        isinstance(row, dict) and registry_failed(row) for row in rows))


class NetworkError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None, category: str = "network_error") -> None:
        super().__init__(message)
        self.status = status
        self.category = category if category in {
            "dns", "tls", "timeout", "connection", "http", "incomplete_response", "invalid_json", "cache_miss",
            "cancelled", "provider_paused", "outside_selection", "request_limit", "redirect_blocked",
        } else "network_error"


class ResponseTooLarge(NetworkError):
    pass


def reject_access_check(body: bytes) -> None:
    """A 200 response can be an interactive check rather than an API result or a file."""
    prefix = body[:8192].removeprefix(b"\xef\xbb\xbf").lower().lstrip()
    if not prefix.startswith((b"<!doctype html", b"<html", b"<head")):
        return
    if (re.search(rb"<title[^>]*>\s*(?:just a moment|access denied|captcha\b|checking your browser"
                  rb"|verify you are human)|/cdn-cgi/challenge-platform/|id=.challenge-form", prefix)
            or b"challenges.cloudflare.com/turnstile/" in prefix
            and re.search(rb"\b(?:you are not a robot|verify (?:that )?you are human)\b", body[:262144], re.I)):
        raise NetworkError("interactive access check", category="provider_paused")


class ServiceHealth:
    """Stop a single public service for this serial job, never retry behind the user's back."""

    def __init__(self):
        self.paused: set[str] = set()
        self._failures: dict[str, int] = {}

    def observe(self, service: str, error: NetworkError | None = None) -> None:
        if error is not None and (error.status in (401, 403, 429) or error.category == "provider_paused"):
            self.paused.add(service)
        elif error is not None and (500 <= (error.status or 0) < 600 or error.category in {
                "timeout", "connection", "dns", "tls", "incomplete_response"}):
            failures = self._failures.get(service, 0) + 1
            self._failures[service] = failures
            if failures >= 3:
                self.paused.add(service)
        else:
            self._failures.pop(service, None)


def _failure_category(error: Exception | None) -> str:
    if isinstance(error, urllib.error.HTTPError):
        return "http"
    cause = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(cause, socket.gaierror):
        return "dns"
    if isinstance(cause, ssl.SSLError):
        return "tls"
    if isinstance(cause, TimeoutError):
        return "timeout"
    if isinstance(cause, http.client.IncompleteRead):
        return "incomplete_response"
    return "connection"


def validate_public_http_url(url: str) -> str:
    """Reject local/file URLs supplied by untrusted scholarly metadata."""

    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise NetworkError("invalid URL") from exc
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise NetworkError("only absolute HTTP(S) URLs are allowed")
    if parsed.username or parsed.password:
        raise NetworkError("URLs containing user information are not allowed")
    if any(ord(char) < 32 for char in url) or "\\" in url:
        raise NetworkError("control characters and backslashes are not allowed in URLs")
    try:
        port = parsed.port
    except ValueError as exc:
        raise NetworkError("invalid URL port") from exc
    if port not in {None, 80, 443}:
        raise NetworkError("only standard web ports are allowed")
    hostname = parsed.hostname.rstrip(".").lower()
    if hostname == "localhost" or hostname.endswith(".localhost") or hostname.endswith(".local"):
        raise NetworkError("local network destinations are not allowed")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        address = None
    if address and (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_unspecified
        or address.is_multicast
    ):
        raise NetworkError("private or special-purpose network destinations are not allowed")
    return urllib.parse.urlunsplit(parsed)


def redact_url(url: str) -> str:
    """No API key, mail address or signed URL query values in diagnostics."""
    try:
        parts = urllib.parse.urlsplit(url)
        return urllib.parse.urlunsplit((parts.scheme, parts.hostname or "", parts.path,
                                        "REDACTED" if parts.query else "", ""))
    except ValueError:
        return "[invalid URL]"


def _public_connection(address: tuple[str, int], timeout: float = 30,
                       source_address: Any = None, **kwargs: Any) -> socket.socket:
    """Resolve once, reject every non-global address, connect to that exact IP.

    Checking DNS and then asking urllib to resolve again permits DNS rebinding.
    TLS still uses the original hostname for SNI and certificate verification.
    """
    hostname, port = address
    entries = list(dict.fromkeys(socket.getaddrinfo(hostname, port, 0, socket.SOCK_STREAM)))
    addresses = [ipaddress.ip_address(entry[4][0]) for entry in entries]
    if not addresses or any(not ip.is_global or ip.is_multicast or ip.is_reserved for ip in addresses):
        raise NetworkError("DNS resolved to a non-public destination")
    # A host with multiple addresses gets one TCP connection budget. DNS
    # resolution, TLS and response reads are separate operations.
    deadline = time.monotonic() + timeout if timeout is not None and timeout > 0 else None
    last_error: OSError | None = None
    for i, (family, kind, proto, _, sockaddr) in enumerate(entries):
        share = timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("connection budget elapsed")
            share = remaining / (len(entries) - i)
        connection = None
        try:
            connection = socket.socket(family, kind, proto)
            connection.settimeout(share)
            if source_address:
                connection.bind(source_address)
            connection.connect(sockaddr)
            connection.settimeout(timeout)
            return connection
        except OSError as exc:
            last_error = exc
            if connection is not None:
                connection.close()
    raise last_error or NetworkError("no public destination could be reached")


class _PublicHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = _public_connection


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = _public_connection


class _PublicHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: Any) -> Any:
        return self.do_open(_PublicHTTPConnection, req)


class _PublicHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: Any) -> Any:
        return self.do_open(_PublicHTTPSConnection, req, context=self._context)


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, policy: Callable[[str, str], bool] | None = None):
        super().__init__()
        self.policy = policy

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        try:
            validate_public_http_url(newurl)
            if self.policy is not None and not self.policy(req.full_url, newurl):
                raise NetworkError("redirect outside selected service", status=code, category="redirect_blocked")
            redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
            # urllib drains a redirect body without any size limit. These HTTP
            # connections are not reused, and read() on a closed HTTPResponse
            # returns EOF, so discard the intermediate body before the drain.
            if redirected is not None and isinstance(fp, http.client.HTTPResponse):
                fp.close()
            return redirected
        except (NetworkError, ValueError):
            if fp is not None:
                fp.close()
            raise


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """An explicit approval of one API call must not extend to another endpoint."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class Response:
    body: bytes
    content_type: str
    final_url: str
    status: int


class HttpClient:
    """Small urllib client with bounded reads, safe redirects, retries and backoff."""

    def __init__(
        self,
        *,
        email: str,
        retries: int = 3,
        backoff_seconds: float = 0.5,
        sleeper: Callable[[float], None] = time.sleep,
        opener: Any | None = None,
        allow_redirects: bool = True,
        redirect_policy: Callable[[str, str], bool] | None = None,
    ) -> None:
        self.email = email.strip()
        self.retries = retries
        self.backoff_seconds = backoff_seconds
        self._last_request_at = 0.0
        self._throttle_lock = threading.Lock()
        self.sleeper = sleeper
        if not allow_redirects and opener is not None:
            raise ValueError("A custom opener cannot guarantee the no-redirect policy")
        if redirect_policy is not None and (not allow_redirects or opener is not None):
            raise ValueError("A redirect policy requires the built-in redirect handler")
        self.opener = opener or urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _PublicHTTPHandler(), _PublicHTTPSHandler(),
            SafeRedirectHandler(redirect_policy) if allow_redirects else _NoRedirectHandler()
        )
        contact = self.email or "contact-not-configured"
        self.user_agent = f"metabolic-literature-pipeline/3.0 (mailto:{contact})"

    def _retry_delay(self, attempt: int, headers: Any | None = None) -> float:
        if headers is not None:
            retry_after = headers.get("Retry-After")
            if retry_after:
                try:
                    return max(0.0, float(retry_after))
                except ValueError:
                    try:
                        parsed = email.utils.parsedate_to_datetime(retry_after)
                        return max(0.0, parsed.timestamp() - time.time())
                    except (TypeError, ValueError, OverflowError):
                        pass
        return min(30.0, self.backoff_seconds * (2**attempt))

    @staticmethod
    def _read_bounded(response: Any, max_bytes: int, *, before_read: Callable[[], None] | None = None,
                      progress: Callable[[int, int | None], None] | None = None) -> bytes:
        content_length = response.headers.get("Content-Length")
        expected = None
        if content_length is not None:
            value = str(content_length).strip()
            if (not value.isascii() or not value.isdecimal() or len(value) > 20
                    or (hasattr(response.headers, "get_all") and len(response.headers.get_all("Content-Length")) != 1)):
                raise NetworkError("invalid Content-Length", category="incomplete_response")
            expected = int(value)
            if expected > max_bytes:
                raise ResponseTooLarge(f"response Content-Length {expected} exceeds {max_bytes} bytes")
        chunks = bytearray()
        read = getattr(response, "read1", response.read) if before_read else response.read
        total = 0
        while True:
            if before_read:
                before_read()
            chunk = read(min(64 * 1024, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ResponseTooLarge(f"response exceeds {max_bytes} bytes")
            chunks.extend(chunk)
            if progress is not None and (expected is None or total < expected):
                progress(total, expected)
        if expected is not None and expected != total:
            raise NetworkError("response length differs from Content-Length", category="incomplete_response")
        return bytes(chunks)

    def request(
        self,
        url: str,
        *,
        timeout: int = 30,
        max_bytes: int = 20 * 1024 * 1024,
        accept: str = "*/*",
        data: bytes | None = None,
    ) -> Response:
        with self._throttle_lock:
            elapsed = time.monotonic() - self._last_request_at
            if elapsed < 0.15:
                self.sleeper(0.15 - elapsed)
            self._last_request_at = time.monotonic()
        safe_url = validate_public_http_url(url)
        request = urllib.request.Request(
            safe_url,
            data=data,
            headers={"User-Agent": self.user_agent, "Accept": accept},
        )
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            if urllib.parse.urlsplit(safe_url).hostname == "api.dblp.org":
                _pace_dblp()
            try:
                with self.opener.open(request, timeout=timeout) as response:
                    status = int(getattr(response, "status", 200))
                    # No pipeline transport issues a Range request. A valid
                    # JSON prefix cannot establish a complete API result.
                    if status == 206 or response.headers.get("Content-Range") is not None:
                        raise NetworkError("unexpected partial response", status=status, category="incomplete_response")
                    if status != 200:
                        raise NetworkError("unexpected HTTP status", status=status, category="http")
                    body = self._read_bounded(response, max_bytes)
                    return Response(
                        body=body,
                        content_type=response.headers.get("Content-Type", ""),
                        final_url=validate_public_http_url(response.geturl()),
                        status=status,
                    )
            except urllib.error.HTTPError as exc:
                last_error = exc
                exc.close()
                if exc.code not in RETRYABLE_STATUS or attempt >= self.retries:
                    break
                delay = self._retry_delay(attempt, exc.headers)
                if delay > 60:
                    # Do not retry earlier than the server asked or block for minutes.
                    break
                self.sleeper(delay)
            except (urllib.error.URLError, TimeoutError, ConnectionError, ssl.SSLError, http.client.IncompleteRead) as exc:
                last_error = exc
                if attempt >= self.retries:
                    break
                self.sleeper(self._retry_delay(attempt))
        category = _failure_category(last_error)
        raise NetworkError(f"request failed after {attempt + 1} attempt(s) ({category}): {redact_url(safe_url)}",
                           status=getattr(last_error, "code", None), category=category) from last_error

    def get_json(self, url: str, *, timeout: int = 40) -> dict[str, Any]:
        response = self.request(
            url,
            timeout=timeout,
            max_bytes=25 * 1024 * 1024,
            accept="application/json",
        )
        reject_access_check(response.body)
        try:
            value = loads(response.body)
        except ValueError as exc:
            raise NetworkError(f"invalid JSON from {redact_url(response.final_url)}", category="invalid_json") from exc
        if not isinstance(value, dict):
            raise NetworkError(f"expected a JSON object from {redact_url(response.final_url)}")
        return value

    def get_text(self, url: str, *, timeout: int = 30) -> tuple[str, str]:
        response = self.request(
            url,
            timeout=timeout,
            max_bytes=5 * 1024 * 1024,
            accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.5",
        )
        charset = "utf-8"
        for part in response.content_type.split(";")[1:]:
            key, _, value = part.strip().partition("=")
            if key.lower() == "charset" and value:
                charset = value.strip("\"'")
        try:
            text = response.body.decode(charset, errors="replace")
        except LookupError:
            text = response.body.decode("utf-8", errors="replace")
        return text, response.final_url

    def get_bytes(
        self,
        url: str,
        *,
        timeout: int = 30,
        max_bytes: int = 50 * 1024 * 1024,
    ) -> Response:
        return self.request(
            url,
            timeout=timeout,
            max_bytes=max_bytes,
            accept="application/pdf,application/octet-stream;q=0.9,*/*;q=0.2",
        )

    def post_bytes(
        self,
        url: str,
        data: bytes,
        *,
        timeout: int = 60,
        max_bytes: int = 25 * 1024 * 1024,
    ) -> Response:
        return self.request(
            url,
            timeout=timeout,
            max_bytes=max_bytes,
            accept="application/xml,text/xml;q=0.9,*/*;q=0.2",
            data=data,
        )
