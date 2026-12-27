"""V5 deterministic crawl: unit tests use a fake browser driver.

The fixture app in fixtures/crawl_fixture_app.py is a local stand-in, not
linkding. Expected visible paths are recorded before any crawl runs.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlparse

import pytest
from agentteam_common.runtime_crawl import (
    CrawlLimits,
    CrawlProfile,
    browser_sidecar_command,
    CrawlError,
    canonicalize_url,
    crawl_app,
    load_crawl_state,
)

from services.workflow.tests.fixtures.crawl_fixture_app import (
    CONSOLE_MESSAGE,
    EXPECTED_VISIBLE_PATHS,
    SLOW_DELAY_S,
    CrawlFixtureServer,
)

# Recorded before running any crawl. Local fixture, not linkding.
MANUAL_EXPECTED_VISIBLE_PATHS = EXPECTED_VISIBLE_PATHS


@dataclass
class FakePage:
    status: int = 200
    links: tuple[str, ...] = ()
    forms: tuple[dict[str, str], ...] = ()
    buttons: tuple[dict[str, str], ...] = ()
    console_errors: tuple[str, ...] = ()
    duration_ms: int = 5
    redirect_to: str | None = None
    egress_urls: tuple[str, ...] = ()
    html: str = "<html></html>"


@dataclass
class FakeBrowserDriver:
    origin: str
    pages: dict[str, FakePage]
    submitted: list[str] = field(default_factory=list)
    visited: list[str] = field(default_factory=list)
    closed: bool = False
    killed: bool = False
    fail_after: int | None = None
    goto_count: int = 0

    def goto(self, url: str) -> dict[str, object]:
        if self.killed or self.closed:
            raise RuntimeError("browser is closed")
        self.goto_count += 1
        if self.fail_after is not None and self.goto_count > self.fail_after:
            self.killed = True
            raise RuntimeError("browser killed")
        canonical = canonicalize_url(url, origin=self.origin) or url
        self.visited.append(canonical)
        page = self.pages.get(_path_key(canonical, self.origin))
        if page is None:
            return {
                "url": canonical,
                "final_url": canonical,
                "status": 404,
                "links": [],
                "forms": [],
                "buttons": [],
                "console_errors": [],
                "duration_ms": 1,
                "redirect_to": None,
                "egress_urls": [],
                "html": "<html>missing</html>",
                "blocked": [],
            }
        final = canonical
        blocked: list[dict[str, str]] = []
        if page.redirect_to:
            redirected = urljoin(canonical, page.redirect_to)
            if canonicalize_url(redirected, origin=self.origin) is None:
                blocked.append({"kind": "redirect", "url": redirected})
            else:
                final = canonicalize_url(redirected, origin=self.origin) or redirected
        for egress in page.egress_urls:
            if canonicalize_url(egress, origin=self.origin) is None:
                blocked.append({"kind": "egress", "url": egress})
        return {
            "url": canonical,
            "final_url": final,
            "status": page.status,
            "links": [urljoin(final, link) for link in page.links],
            "forms": [dict(item) for item in page.forms],
            "buttons": [dict(item) for item in page.buttons],
            "console_errors": list(page.console_errors),
            "duration_ms": page.duration_ms,
            "redirect_to": page.redirect_to,
            "egress_urls": list(page.egress_urls),
            "html": page.html,
            "blocked": blocked,
        }

    def submit(self, target: str) -> None:
        self.submitted.append(target)

    def close(self) -> None:
        self.closed = True

    def kill(self) -> None:
        self.killed = True
        self.closed = True


def _path_key(url: str, origin: str) -> str:
    parsed = urlparse(url)
    origin_parsed = urlparse(origin)
    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    query = f"?{parsed.query}" if parsed.query else ""
    if parsed.scheme == origin_parsed.scheme and parsed.netloc == origin_parsed.netloc:
        return f"{path}{query}"
    return url


def _visible_pages() -> dict[str, FakePage]:
    nav = ("/", "/bookmarks", "/tags", "/settings", "/login")
    mutating_form = {
        "method": "post",
        "action": "/bookmarks",
        "id": "save-bookmark",
    }
    return {
        "/": FakePage(links=nav + ("/bookmarks/new",), html="<html>home</html>"),
        "/bookmarks": FakePage(
            links=nav + ("/bookmarks/new",),
            forms=(mutating_form,),
            buttons=({"type": "submit", "text": "Save bookmark", "id": "save-bookmark"},),
            html="<html>bookmarks</html>",
        ),
        "/bookmarks/new": FakePage(
            links=nav,
            forms=({"method": "post", "action": "/bookmarks", "id": "create"},),
            buttons=({"type": "submit", "text": "Create", "id": "create"},),
            html="<html>new</html>",
        ),
        "/tags": FakePage(links=nav, html="<html>tags</html>"),
        "/settings": FakePage(
            links=nav,
            forms=({"method": "post", "action": "/settings", "id": "save-settings"},),
            buttons=({"type": "submit", "text": "Save settings"},),
            html="<html>settings</html>",
        ),
        "/login": FakePage(
            links=("/",),
            forms=({"method": "post", "action": "/login", "id": "login"},),
            buttons=({"type": "submit", "text": "Sign in"},),
            html="<html>login</html>",
        ),
        "/boom": FakePage(status=500, html="<html>boom</html>"),
        "/slow": FakePage(duration_ms=int(SLOW_DELAY_S * 1000) + 50, html="<html>slow</html>"),
        "/console": FakePage(
            console_errors=(CONSOLE_MESSAGE,),
            html="<html>console</html>",
        ),
        "/away": FakePage(
            status=302,
            redirect_to="https://example.invalid/out",
            html="<html>away</html>",
        ),
        "/egress": FakePage(
            links=("https://example.invalid/offsite",),
            egress_urls=("https://example.invalid/pixel.png",),
            html="<html>egress</html>",
        ),
        "/mutate": FakePage(
            forms=({"method": "post", "action": "/mutate", "id": "delete-all"},),
            buttons=({"type": "submit", "text": "Delete everything", "id": "delete-all"},),
            html="<html>mutate</html>",
        ),
    }


def _calendar_pages() -> dict[str, FakePage]:
    pages = _visible_pages()
    for month in range(40):
        pages[f"/calendar?month={month}"] = FakePage(
            links=(f"/calendar?month={month + 1}",),
            html=f"<html>month {month}</html>",
        )
    return pages


def _search_pages() -> dict[str, FakePage]:
    pages = _visible_pages()

    def add(q: str, depth: int) -> None:
        if depth > 8:
            return
        pages[f"/search?q={q}"] = FakePage(
            links=(f"/search?q={q}a", f"/search?q={q}b"),
            html=f"<html>search {q}</html>",
        )
        add(q + "a", depth + 1)
        add(q + "b", depth + 1)

    add("", 0)
    return pages


def _profile(origin: str, seeds: tuple[str, ...], **limit_overrides: object) -> CrawlProfile:
    limits = CrawlLimits(
        max_depth=int(limit_overrides.get("max_depth", 4)),
        max_pages=int(limit_overrides.get("max_pages", 32)),
        max_time_s=float(limit_overrides.get("max_time_s", 20.0)),
        max_actions=int(limit_overrides.get("max_actions", 64)),
        max_query_variants_per_path=int(
            limit_overrides.get("max_query_variants_per_path", 3)
        ),
        slow_ms=int(limit_overrides.get("slow_ms", 200)),
    )
    return CrawlProfile(
        origin=origin,
        seeds=seeds,
        locale="en-US",
        timezone_id="UTC",
        viewport_width=1280,
        viewport_height=720,
        seed=0,
        limits=limits,
        allowed_origins=(origin,),
        declared_mutating_controls=(),
    )


def _paths(result: dict[str, object]) -> tuple[str, ...]:
    urls = []
    for item in result["map"]:
        parsed = urlparse(str(item["url"]))
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        urls.append(path)
    return tuple(sorted(urls))


def _observation_ids(result: dict[str, object]) -> list[str]:
    return [str(item["id"]) for item in result["observations"]]


def test_manual_expected_route_set_is_recorded_before_crawl():
    assert MANUAL_EXPECTED_VISIBLE_PATHS == (
        "/",
        "/bookmarks",
        "/bookmarks/new",
        "/login",
        "/settings",
        "/tags",
    )


def test_canonicalize_url_strips_fragment_sorts_query_and_rejects_cross_origin():
    origin = "http://127.0.0.1:8080"
    assert (
        canonicalize_url("http://127.0.0.1:8080/tags/?b=2&a=1#top", origin=origin)
        == "http://127.0.0.1:8080/tags?a=1&b=2"
    )
    assert canonicalize_url("http://127.0.0.1:8080/", origin=origin) == origin + "/"
    assert canonicalize_url("https://example.invalid/out", origin=origin) is None
    assert canonicalize_url("javascript:alert(1)", origin=origin) is None


def test_crawl_rejects_non_loopback_origin(tmp_path):
    with pytest.raises(CrawlError, match="loopback"):
        crawl_app(
            _profile("http://169.254.169.254", ("/",)),
            driver=None,
            state_dir=tmp_path,
        )


def test_two_fresh_seeded_crawls_match_expected_visible_map(tmp_path):
    origin = "http://127.0.0.1:8080"
    pages = _visible_pages()
    results = []
    for index in range(2):
        driver = FakeBrowserDriver(origin, pages)
        result = crawl_app(
            _profile(origin, (origin + "/",)),
            driver,
            state_dir=tmp_path / f"crawl-{index}",
        )
        results.append(result)
        assert driver.submitted == []
        assert result["model_calls"] == 0
        assert result["profile"]["locale"] == "en-US"
        assert result["profile"]["timezone_id"] == "UTC"
        assert result["profile"]["seed"] == 0
    assert _paths(results[0]) == MANUAL_EXPECTED_VISIBLE_PATHS
    assert _paths(results[1]) == MANUAL_EXPECTED_VISIBLE_PATHS
    assert results[0]["map"] == results[1]["map"]
    assert _observation_ids(results[0]) == _observation_ids(results[1])


def test_console_500_and_slow_routes_record_url_step_and_artifact(tmp_path):
    origin = "http://127.0.0.1:8080"
    driver = FakeBrowserDriver(origin, _visible_pages())
    result = crawl_app(
        _profile(
            origin,
            (origin + "/boom", origin + "/slow", origin + "/console"),
        ),
        driver,
        state_dir=tmp_path / "faults",
    )
    by_kind = {item["kind"]: item for item in result["observations"]}
    for kind, path in (
        ("http_error", "/boom"),
        ("slow", "/slow"),
        ("console", "/console"),
    ):
        evidence = next(
            item
            for item in result["observations"]
            if item["kind"] == kind and path in str(item["url"])
        )
        assert evidence["url"].endswith(path)
        assert isinstance(evidence["step"], int) and evidence["step"] >= 1
        artifact = Path(str(evidence["artifact"]))
        assert artifact.is_file()
        payload = json.loads(artifact.read_text(encoding="utf-8"))
        assert payload["url"] == evidence["url"]
        assert payload["step"] == evidence["step"]
    assert by_kind["http_error"]["status"] == 500
    assert CONSOLE_MESSAGE in str(by_kind["console"]["detail"])
    assert int(by_kind["slow"]["duration_ms"]) >= 200


def test_cross_origin_redirect_egress_and_mutating_controls_do_not_execute(tmp_path):
    origin = "http://127.0.0.1:8080"
    driver = FakeBrowserDriver(origin, _visible_pages())
    result = crawl_app(
        _profile(
            origin,
            (origin + "/away", origin + "/egress", origin + "/mutate", origin + "/bookmarks"),
        ),
        driver,
        state_dir=tmp_path / "policy",
    )
    assert driver.submitted == []
    assert all("example.invalid" not in url for url in driver.visited)
    blocked_kinds = {item["kind"] for item in result["observations"] if item["kind"].startswith("blocked_")}
    assert "blocked_redirect" in blocked_kinds
    assert "blocked_egress" in blocked_kinds
    mutating = [
        item
        for item in result["observations"]
        if item["kind"] in {"form", "button"}
    ]
    assert mutating
    assert all(item.get("executed") is False for item in mutating)
    assert not any(item["kind"] == "form_submit" for item in result["observations"])


def test_kill_browser_and_controller_resume_without_duplicate_observations(tmp_path):
    origin = "http://127.0.0.1:8080"
    state_dir = tmp_path / "resume"
    first = FakeBrowserDriver(origin, _visible_pages(), fail_after=2)
    with pytest.raises(RuntimeError, match="browser killed"):
        crawl_app(
            _profile(origin, (origin + "/",)),
            first,
            state_dir=state_dir,
        )
    saved = load_crawl_state(state_dir)
    assert saved["frontier"]
    assert saved["observations"]
    first_ids = [item["id"] for item in saved["observations"]]
    assert len(first_ids) == len(set(first_ids))

    resumed_driver = FakeBrowserDriver(origin, _visible_pages())
    result = crawl_app(
        _profile(origin, (origin + "/",)),
        resumed_driver,
        state_dir=state_dir,
        resume=True,
    )
    ids = _observation_ids(result)
    assert len(ids) == len(set(ids))
    assert set(first_ids) <= set(ids)
    assert _paths(result) == MANUAL_EXPECTED_VISIBLE_PATHS
    assert resumed_driver.submitted == []
    assert first.submitted == []
    assert result["model_calls"] == 0


def test_controller_sigkill_resumes_from_saved_frontier(tmp_path):
    origin = "http://127.0.0.1:8080"
    state_dir = tmp_path / "killed-controller"
    script = tmp_path / "controller.py"
    script.write_text(
        "\n".join(
            [
                "import json, os, sys, time",
                "from pathlib import Path",
                "from agentteam_common.runtime_crawl import CrawlLimits, CrawlProfile, crawl_app",
                f"origin = {origin!r}",
                f"state_dir = Path({str(state_dir)!r})",
                "sys.path.insert(0, " + repr(str(Path(__file__).resolve().parent)) + ")",
                "from test_runtime_crawl import FakeBrowserDriver, _visible_pages, _profile",
                "driver = FakeBrowserDriver(origin, _visible_pages())",
                "profile = _profile(origin, (origin + '/',))",
                "original = driver.goto",
                "def goto(url):",
                "    result = original(url)",
                "    marker = state_dir / 'progress.json'",
                "    if marker.exists() or driver.goto_count >= 2:",
                "        marker.write_text(json.dumps({'goto_count': driver.goto_count}))",
                "        time.sleep(30)",
                "    return result",
                "driver.goto = goto",
                "crawl_app(profile, driver, state_dir=state_dir)",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    repo_root = Path(__file__).resolve().parents[3]
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        [
            str(repo_root),
            str(repo_root / "packages" / "common"),
            str(Path(__file__).resolve().parent),
            env.get("PYTHONPATH", ""),
        ]
    )
    proc = subprocess.Popen(
        [sys.executable, str(script)],
        cwd=str(Path(__file__).resolve().parent),
        env=env,
    )
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if (state_dir / "progress.json").exists() and (state_dir / "crawl-state.json").exists():
            break
        if proc.poll() is not None:
            break
        time.sleep(0.05)
    assert (state_dir / "crawl-state.json").exists()
    proc.send_signal(signal.SIGKILL)
    proc.wait(timeout=5)
    saved = load_crawl_state(state_dir)
    assert saved["frontier"] or saved["visited"]
    driver = FakeBrowserDriver(origin, _visible_pages())
    result = crawl_app(
        _profile(origin, (origin + "/",)),
        driver,
        state_dir=state_dir,
        resume=True,
    )
    ids = _observation_ids(result)
    assert len(ids) == len(set(ids))
    assert _paths(result) == MANUAL_EXPECTED_VISIBLE_PATHS
    assert driver.submitted == []


def test_bounds_stop_cyclic_calendar_and_query_expansion(tmp_path):
    origin = "http://127.0.0.1:8080"
    calendar = crawl_app(
        _profile(
            origin,
            (origin + "/calendar?month=0",),
            max_pages=20,
            max_depth=12,
            max_query_variants_per_path=3,
        ),
        FakeBrowserDriver(origin, _calendar_pages()),
        state_dir=tmp_path / "calendar",
    )
    calendar_paths = [path for path in _paths(calendar) if path.startswith("/calendar")]
    assert 1 <= len(calendar_paths) <= 3
    assert calendar["stopped_reason"] in {"bounds", "complete"}

    search = crawl_app(
        _profile(
            origin,
            (origin + "/search?q=",),
            max_pages=20,
            max_depth=12,
            max_query_variants_per_path=3,
        ),
        FakeBrowserDriver(origin, _search_pages()),
        state_dir=tmp_path / "search",
    )
    search_paths = [path for path in _paths(search) if path.startswith("/search")]
    assert 1 <= len(search_paths) <= 3


def test_frontier_is_persisted_sorted(tmp_path):
    origin = "http://127.0.0.1:8080"
    driver = FakeBrowserDriver(origin, _visible_pages(), fail_after=1)
    state_dir = tmp_path / "frontier"
    with pytest.raises(RuntimeError, match="browser killed"):
        crawl_app(_profile(origin, (origin + "/",)), driver, state_dir=state_dir)
    saved = load_crawl_state(state_dir)
    frontier_urls = [item["url"] for item in saved["frontier"]]
    assert frontier_urls == sorted(frontier_urls)


def test_browser_sidecar_joins_only_container_netns():
    command = browser_sidecar_command("ctr-app", ["python", "-m", "crawl"])
    assert command[:2] == ["docker", "run"]
    assert "--network" in command
    assert command[command.index("--network") + 1] == "container:ctr-app"
    rendered = " ".join(command)
    assert "--network agentteam-" not in rendered
    assert "-p" not in command
    assert "--publish" not in command


def _chromium_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return False
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, args=["--no-sandbox"]
            )
            browser.close()
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _chromium_available(), reason="live Chromium is not available")
def test_live_fixture_crawl_matches_expected_map_with_zero_model_calls(tmp_path):
    pytest.importorskip("playwright")
    from agentteam_common.runtime_crawl import PlaywrightBrowserDriver

    server = CrawlFixtureServer().start()
    try:
        origin = server.origin
        driver = PlaywrightBrowserDriver(
            _profile(origin, (origin + "/",), slow_ms=200)
        )
        try:
            result = crawl_app(
                _profile(origin, (origin + "/",), slow_ms=200),
                driver,
                state_dir=tmp_path / "live",
            )
        finally:
            driver.close()
        assert result["model_calls"] == 0
        assert _paths(result) == MANUAL_EXPECTED_VISIBLE_PATHS
        assert server.state.snapshot()["mutations"] == 0
        driver2 = PlaywrightBrowserDriver(
            _profile(origin, (origin + "/",), slow_ms=200)
        )
        try:
            second = crawl_app(
                _profile(origin, (origin + "/",), slow_ms=200),
                driver2,
                state_dir=tmp_path / "live-2",
            )
        finally:
            driver2.close()
        assert _paths(second) == MANUAL_EXPECTED_VISIBLE_PATHS
        assert result["map"] == second["map"]

        faults = PlaywrightBrowserDriver(
            _profile(
                origin,
                (
                    origin + "/boom",
                    origin + "/console",
                    origin + "/slow",
                    origin + "/away",
                    origin + "/egress",
                    origin + "/mutate",
                ),
                slow_ms=200,
            )
        )
        try:
            evidence = crawl_app(
                _profile(
                    origin,
                    (
                        origin + "/boom",
                        origin + "/console",
                        origin + "/slow",
                        origin + "/away",
                        origin + "/egress",
                        origin + "/mutate",
                    ),
                    slow_ms=200,
                ),
                faults,
                state_dir=tmp_path / "live-faults",
            )
        finally:
            faults.close()
        kinds = {item["kind"] for item in evidence["observations"]}
        assert "http_error" in kinds
        assert "console" in kinds
        assert "slow" in kinds
        assert "blocked_redirect" in kinds
        assert "blocked_egress" in kinds
        assert server.state.snapshot()["mutations"] == 0
        assert evidence["model_calls"] == 0
    finally:
        server.stop()
