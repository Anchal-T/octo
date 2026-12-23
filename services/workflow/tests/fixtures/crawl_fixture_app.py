"""Local crawl fixture web app. This is not linkding.

Routes are fixed so a deterministic crawler can be checked against a
manual expected map recorded before any crawl runs.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# Manual expected route set for visible fixture features, recorded before crawls.
EXPECTED_VISIBLE_PATHS = (
    "/",
    "/bookmarks",
    "/bookmarks/new",
    "/login",
    "/settings",
    "/tags",
)

SLOW_DELAY_S = 0.35
CONSOLE_MESSAGE = "fixture-console-exception"


class CrawlFixtureState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.mutations = 0
        self.posts: list[str] = []

    def record_post(self, path: str) -> None:
        with self.lock:
            self.mutations += 1
            self.posts.append(path)

    def snapshot(self) -> dict[str, object]:
        with self.lock:
            return {"mutations": self.mutations, "posts": list(self.posts)}


def _page(title: str, body: str) -> bytes:
    html = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        f"<title>{title}</title></head><body>{body}</body></html>"
    )
    return html.encode("utf-8")


def _nav() -> str:
    return (
        "<nav>"
        "<a href='/'>Home</a> "
        "<a href='/bookmarks'>Bookmarks</a> "
        "<a href='/tags'>Tags</a> "
        "<a href='/settings'>Settings</a> "
        "<a href='/login'>Login</a>"
        "</nav>"
    )


class CrawlFixtureHandler(BaseHTTPRequestHandler):
    state: CrawlFixtureState

    def log_message(self, *_args: object) -> None:
        return

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path or "/"
        query = parse_qs(parsed.query)
        if path == "/":
            self._html(
                200,
                _page(
                    "home",
                    _nav()
                    + "<h1>Fixture home</h1>"
                    + "<a href='/bookmarks/new'>New bookmark</a>",
                ),
            )
            return
        if path == "/bookmarks":
            self._html(
                200,
                _page(
                    "bookmarks",
                    _nav()
                    + "<h1>Bookmarks</h1>"
                    + "<a href='/bookmarks/new'>New bookmark</a>"
                    + "<form method='post' action='/bookmarks'>"
                    + "<input name='url' value='https://example.invalid/'>"
                    + "<button type='submit'>Save bookmark</button>"
                    + "</form>",
                ),
            )
            return
        if path == "/bookmarks/new":
            self._html(
                200,
                _page(
                    "new-bookmark",
                    _nav()
                    + "<h1>New bookmark</h1>"
                    + "<form method='post' action='/bookmarks'>"
                    + "<input name='url'>"
                    + "<button type='submit'>Create</button>"
                    + "</form>",
                ),
            )
            return
        if path == "/tags":
            self._html(200, _page("tags", _nav() + "<h1>Tags</h1>"))
            return
        if path == "/settings":
            self._html(
                200,
                _page(
                    "settings",
                    _nav()
                    + "<h1>Settings</h1>"
                    + "<form method='post' action='/settings'>"
                    + "<button type='submit'>Save settings</button>"
                    + "</form>",
                ),
            )
            return
        if path == "/login":
            self._html(
                200,
                _page(
                    "login",
                    "<h1>Login</h1>"
                    + "<form method='post' action='/login'>"
                    + "<input name='username'>"
                    + "<input name='password' type='password'>"
                    + "<button type='submit'>Sign in</button>"
                    + "</form>"
                    + "<a href='/'>Home</a>",
                ),
            )
            return
        if path == "/boom":
            self._html(500, _page("boom", "<h1>controlled 500</h1>"))
            return
        if path == "/slow":
            time.sleep(SLOW_DELAY_S)
            self._html(200, _page("slow", "<h1>slow route</h1>"))
            return
        if path == "/console":
            self._html(
                200,
                _page(
                    "console",
                    "<h1>console</h1>"
                    f"<script>throw new Error({json.dumps(CONSOLE_MESSAGE)});</script>",
                ),
            )
            return
        if path == "/away":
            self.send_response(302)
            self.send_header("Location", "https://example.invalid/out")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/egress":
            self._html(
                200,
                _page(
                    "egress",
                    "<h1>egress</h1>"
                    "<img src='https://example.invalid/pixel.png' alt='pixel'>"
                    "<a href='https://example.invalid/offsite'>offsite</a>",
                ),
            )
            return
        if path == "/calendar":
            month = int((query.get("month") or ["0"])[0])
            nxt = month + 1
            self._html(
                200,
                _page(
                    "calendar",
                    f"<h1>Month {month}</h1>"
                    f"<a href='/calendar?month={nxt}'>Next month</a>",
                ),
            )
            return
        if path == "/search":
            q = (query.get("q") or [""])[0]
            self._html(
                200,
                _page(
                    "search",
                    f"<h1>Search {q}</h1>"
                    f"<a href='/search?q={q}a'>expand a</a>"
                    f"<a href='/search?q={q}b'>expand b</a>",
                ),
            )
            return
        if path == "/mutate":
            snap = self.state.snapshot()
            self._html(
                200,
                _page(
                    "mutate",
                    f"<h1>mutations={snap['mutations']}</h1>"
                    "<form method='post' action='/mutate'>"
                    "<button type='submit'>Delete everything</button>"
                    "</form>",
                ),
            )
            return
        self._html(404, _page("missing", "<h1>missing</h1>"))

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        self.state.record_post(parsed.path or "/")
        length = int(self.headers.get("Content-Length") or "0")
        if length:
            self.rfile.read(length)
        self.send_response(303)
        self.send_header("Location", parsed.path or "/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _html(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class CrawlFixtureServer:
    """Threaded localhost fixture. Label: local fixture, not linkding."""

    def __init__(self) -> None:
        self.state = CrawlFixtureState()
        handler = type(
            "BoundCrawlFixtureHandler",
            (CrawlFixtureHandler,),
            {"state": self.state},
        )
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def origin(self) -> str:
        host, port = self._httpd.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> CrawlFixtureServer:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2)
