"""Download a SCIP index that CI already built, so this host never has to run Node.

An index depends only on the commit, so it can be built anywhere. The fork's GitHub
Actions workflow publishes `<sha>.json.gz` as an asset of one rolling release;
`IndexSource` fetches one of them into the cache the memory service reads.

What is checked before anything is stored (the cache is trusted by the service):

- the base URL is HTTPS, or plain HTTP only for a loopback address, and carries no
  credentials, query or fragment;
- a redirect may only go to HTTPS, or stay on the same origin as the base URL (GitHub
  answers a release download with a redirect to its asset host);
- the download and the unpacked JSON each stay under a size cap, enforced while
  streaming, so a decompression bomb cannot fill the disk or memory;
- the gzip stream is complete, and the JSON loads with the same parser the service
  uses, so an index that is stored is an index the service can read.

The trust root is whoever can write the release, that is, the owner of the fork. This
module does not sign or pin anything beyond that.
"""

from __future__ import annotations

import ipaddress
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Iterator
from http.client import HTTPException
from pathlib import Path

from .scip import ScipIndex

USER_AGENT = "agent-team-prewarm/1 (+https://github.com/Anchal-T)"
_FULL_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_CHUNK = 64 * 1024


class IndexFetchError(Exception):
    """A published index could not be fetched or did not pass the checks."""


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _origin(url: str) -> tuple[str, str | None, int | None]:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme, parts.hostname, parts.port


class _SafeRedirects(urllib.request.HTTPRedirectHandler):
    max_redirections = 5

    def __init__(self, origin: tuple[str, str | None, int | None]) -> None:
        self._origin = origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = urllib.parse.urlsplit(newurl)
        if parts.scheme != "https" and _origin(newurl) != self._origin:
            raise IndexFetchError(
                f"refusing a redirect to {parts.scheme}://{parts.hostname}: "
                "redirects must go to HTTPS or stay on the same origin"
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class IndexSource:
    """A base URL under which `<sha>.json.gz` files are published."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 15.0,
        total_timeout: float = 90.0,
        max_compressed_bytes: int = 64 * 1024 * 1024,
        max_json_bytes: int = 64 * 1024 * 1024,
    ) -> None:
        parts = urllib.parse.urlsplit(base_url or "")
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"index source must be an http(s) URL, got {base_url!r}")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError(
                "index source must not carry credentials, a query or a fragment"
            )
        if parts.scheme == "http" and not _is_loopback(parts.hostname):
            raise ValueError("index source must be HTTPS (plain HTTP is for loopback)")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.total_timeout = total_timeout
        self.max_compressed_bytes = max_compressed_bytes
        self.max_json_bytes = max_json_bytes
        self._opener = urllib.request.build_opener(_SafeRedirects(_origin(base_url)))

    def url_for(self, sha: str) -> str:
        if not _FULL_SHA.fullmatch(sha or ""):
            raise ValueError("commit must be a full lowercase hexadecimal Git SHA")
        return f"{self.base_url}/{sha}.json.gz"

    def fetch(self, sha: str, dest: Path) -> bool:
        """Store the published index for `sha` at `dest`.

        Returns False when nothing is published for that commit (HTTP 404), True when
        it was stored. Anything else that goes wrong raises IndexFetchError and leaves
        `dest` untouched.
        """
        url = self.url_for(sha)
        request = urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
        )
        try:
            response = self._opener.open(request, timeout=self.timeout)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return False
            raise IndexFetchError(f"{url}: HTTP {error.code}") from None
        except urllib.error.URLError as error:
            raise IndexFetchError(f"{url}: {_reason(error.reason)}") from None
        except (TimeoutError, OSError, HTTPException) as error:
            raise IndexFetchError(f"{url}: {_reason(error)}") from None

        with response:
            declared = response.headers.get("Content-Length")
            if (
                declared
                and declared.isdigit()
                and int(declared) > self.max_compressed_bytes
            ):
                raise IndexFetchError(
                    f"{url}: download is larger than {self.max_compressed_bytes} bytes"
                )
            created = not dest.parent.exists()
            dest.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(dir=dest.parent, suffix=".json")
            try:
                with os.fdopen(fd, "wb") as output:
                    try:
                        self._unpack(response, output, url)
                    except (TimeoutError, OSError, HTTPException) as error:
                        raise IndexFetchError(f"{url}: {_reason(error)}") from None
                try:
                    ScipIndex.load(temporary, sha=sha)
                except (ValueError, TypeError, UnicodeDecodeError) as error:
                    raise IndexFetchError(
                        f"{url}: not a SCIP index ({type(error).__name__}: {error})"[
                            :300
                        ]
                    ) from None
                os.replace(temporary, dest)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
                if created:
                    try:
                        dest.parent.rmdir()  # only succeeds while it is still empty
                    except OSError:
                        pass
        return True

    def _chunks(self, response, url: str) -> Iterator[bytes]:
        deadline = time.monotonic() + self.total_timeout
        received = 0
        while True:
            chunk = response.read(_CHUNK)
            if not chunk:
                return
            received += len(chunk)
            if received > self.max_compressed_bytes:
                raise IndexFetchError(
                    f"{url}: download is larger than {self.max_compressed_bytes} bytes"
                )
            if time.monotonic() > deadline:
                raise IndexFetchError(f"{url}: timed out after {self.total_timeout}s")
            yield chunk

    def _unpack(self, response, output, url: str) -> None:
        inflater = zlib.decompressobj(wbits=zlib.MAX_WBITS | 16)  # gzip framing
        written = 0

        def feed(data: bytes) -> None:
            nonlocal written
            try:
                while True:
                    room = self.max_json_bytes - written
                    piece = inflater.decompress(data, room + 1)
                    written += len(piece)
                    if written > self.max_json_bytes:
                        raise IndexFetchError(
                            f"{url}: unpacked index is larger than "
                            f"{self.max_json_bytes} bytes"
                        )
                    output.write(piece)
                    data = inflater.unconsumed_tail
                    if not piece and not data:
                        return
            except zlib.error as error:
                raise IndexFetchError(f"{url}: not valid gzip ({error})") from None

        for chunk in self._chunks(response, url):
            feed(chunk)
        feed(b"")
        if not inflater.eof:
            raise IndexFetchError(f"{url}: download is truncated (incomplete gzip)")
        if inflater.unused_data:
            raise IndexFetchError(f"{url}: unexpected data after the gzip stream")


def _reason(error: object) -> str:
    text = str(error) or type(error).__name__
    if isinstance(error, TimeoutError) or "timed out" in text:
        return "timed out"
    return text[:160]
