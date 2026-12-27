"""Deterministic local crawl of an approved app. No model calls.

D5/D6/D7 recommendations (not owner decisions):
- D5: run browser apps in Linux containers.
- D6: use synthetic local identities rather than real user accounts.
- D7: keep crawl depth, page, time, action, and query-expansion bounds small.

The browser runner joins only the app container netns
(``--network container:<id>``). Forms and buttons are observed and not
submitted unless a control is explicitly declared mutating.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from .atomic_write import canonical_json_bytes, publish_bytes_atomically
from .ids import stable_id

_SKIP_SCHEMES = frozenset({"javascript", "mailto", "data", "about"})
_STATE_NAME = "crawl-state.json"


class CrawlError(ValueError):
    pass


@dataclass(frozen=True)
class CrawlLimits:
    max_depth: int = 4
    max_pages: int = 32
    max_time_s: float = 30.0
    max_actions: int = 64
    max_query_variants_per_path: int = 3
    slow_ms: int = 2000


@dataclass(frozen=True)
class CrawlProfile:
    origin: str
    seeds: tuple[str, ...]
    locale: str = "en-US"
    timezone_id: str = "UTC"
    viewport_width: int = 1280
    viewport_height: int = 720
    seed: int = 0
    limits: CrawlLimits = CrawlLimits()
    allowed_origins: tuple[str, ...] = ()
    declared_mutating_controls: tuple[str, ...] = ()


class BrowserDriver(Protocol):
    def goto(self, url: str) -> dict[str, object]: ...

    def close(self) -> None: ...


def canonicalize_url(
    url: str, *, origin: str, base: str | None = None
) -> str | None:
    """Return a same-origin canonical URL, or None when the URL is out of policy."""
    if not url or not isinstance(url, str):
        return None
    stripped = url.strip()
    scheme = urlparse(stripped).scheme.lower()
    if scheme in _SKIP_SCHEMES:
        return None
    joined = urljoin(base or origin, stripped)
    parsed = urlparse(joined)
    allowed = urlparse(origin)
    if parsed.scheme.lower() not in {"http", "https"}:
        return None
    if not _same_origin(parsed, allowed):
        return None
    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/") or "/"
    query = urlencode(sorted(parse_qsl(parsed.query, keep_blank_values=True)))
    return urlunparse(
        (allowed.scheme.lower(), allowed.netloc, path, "", query, "")
    )


def browser_sidecar_command(
    container_id: str,
    command: list[str],
    *,
    image: str = "python:3.12-slim",
) -> list[str]:
    """Build a sidecar command that shares only the app container netns."""
    if not container_id or container_id.startswith("-"):
        raise CrawlError("container id is required")
    return [
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--network",
        f"container:{container_id}",
        image,
        *command,
    ]


def load_crawl_state(state_dir: Path) -> dict[str, object]:
    path = Path(state_dir) / _STATE_NAME
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise CrawlError("crawl state is unreadable") from error
    if not isinstance(payload, dict):
        raise CrawlError("crawl state is unreadable")
    return payload


def crawl_app(
    profile: CrawlProfile,
    driver: BrowserDriver,
    *,
    state_dir: Path,
    resume: bool = False,
) -> dict[str, object]:
    """Crawl ``profile.origin`` with a stable frontier and no model calls."""
    state_dir = Path(state_dir)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    artifact_dir = state_dir / "artifacts"
    artifact_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    allowed_origins = profile.allowed_origins or (profile.origin,)
    if profile.origin not in allowed_origins:
        raise CrawlError("origin is not on the allowlist")
    _require_loopback_origin(profile.origin)

    state = _initial_state(profile)
    if resume and (state_dir / _STATE_NAME).is_file():
        loaded = load_crawl_state(state_dir)
        if loaded.get("origin") != _canonical_origin(profile.origin):
            raise CrawlError("saved crawl origin does not match profile")
        state = loaded

    started = time.monotonic()
    stopped_reason = "complete"
    try:
        while True:
            if _bounds_hit(profile, state, started):
                stopped_reason = "bounds"
                break
            frontier = _sorted_frontier(state["frontier"])
            state["frontier"] = frontier
            if not frontier:
                stopped_reason = "complete"
                break
            item = frontier.pop(0)
            url = str(item["url"])
            depth = int(item["depth"])
            if url in state["visited"]:
                state["frontier"] = frontier
                _persist(state_dir, state)
                continue
            if not _query_allowed(profile, state, url):
                state["frontier"] = frontier
                _persist(state_dir, state)
                continue
            # Keep the in-flight URL on the frontier until the page is saved
            # so a killed browser or controller can resume it.
            state["frontier"] = _sorted_frontier([item, *frontier])
            _persist(state_dir, state)
            snapshot = driver.goto(url)
            state["actions"] = int(state["actions"]) + 1
            step = int(state["step"]) + 1
            state["step"] = step
            _record_page(
                profile,
                state,
                snapshot,
                requested=url,
                depth=depth,
                step=step,
                artifact_dir=artifact_dir,
            )
            _enqueue_links(profile, state, snapshot, depth=depth)
            state["visited"] = sorted(set(state["visited"]) | {url})
            state["frontier"] = _sorted_frontier(
                [
                    entry
                    for entry in state["frontier"]
                    if str(entry.get("url")) != url
                ]
            )
            _persist(state_dir, state)
    except Exception:
        state["frontier"] = _sorted_frontier(state["frontier"])
        _persist(state_dir, state)
        raise

    state["stopped_reason"] = stopped_reason
    state["frontier"] = _sorted_frontier(state["frontier"])
    _persist(state_dir, state)
    return _result(profile, state)


class PlaywrightBrowserDriver:
    """Live Chromium driver with fixed locale, timezone, viewport, and seed."""

    def __init__(self, profile: CrawlProfile) -> None:
        from playwright.sync_api import sync_playwright

        self.profile = profile
        self._console: list[str] = []
        self._blocked: list[dict[str, str]] = []
        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(
            headless=True,
            args=["--no-sandbox", f"--js-flags=--random-seed={profile.seed}"],
        )
        self._context = self._browser.new_context(
            locale=profile.locale,
            timezone_id=profile.timezone_id,
            viewport={
                "width": profile.viewport_width,
                "height": profile.viewport_height,
            },
        )
        self._page = self._context.new_page()
        self._page.on("pageerror", self._on_page_error)
        self._page.on("console", self._on_console)
        self._cdp = self._context.new_cdp_session(self._page)
        self._cdp.on("Fetch.requestPaused", self._on_fetch_paused)
        self._cdp.send("Fetch.enable", {"patterns": [{"urlPattern": "*"}]})

    def goto(self, url: str) -> dict[str, object]:
        self._console = []
        self._blocked = []
        started = time.monotonic()
        try:
            response = self._page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=max(1000, int(self.profile.limits.max_time_s * 1000)),
            )
        except Exception:  # noqa: BLE001
            duration_ms = int((time.monotonic() - started) * 1000)
            canonical = canonicalize_url(url, origin=self.profile.origin) or url
            blocked = list(self._blocked)
            if not any(item.get("kind") == "redirect" for item in blocked):
                blocked.append({"kind": "redirect", "url": canonical})
            self._reset_page()
            return {
                "url": canonical,
                "final_url": canonical,
                "status": None,
                "links": [],
                "forms": [],
                "buttons": [],
                "console_errors": list(self._console),
                "duration_ms": duration_ms,
                "redirect_to": None,
                "egress_urls": [
                    item["url"] for item in blocked if item.get("kind") == "egress"
                ],
                "html": "",
                "blocked": blocked,
            }

        duration_ms = int((time.monotonic() - started) * 1000)
        extracted = self._page.evaluate(
            """() => ({
                links: [...document.querySelectorAll('a[href]')].map(a => a.href),
                forms: [...document.querySelectorAll('form')].map(form => ({
                    method: (form.getAttribute('method') || 'get').toLowerCase(),
                    action: form.action || '',
                    id: form.id || ''
                })),
                buttons: [...document.querySelectorAll('button, input[type=submit]')].map(el => ({
                    type: (el.getAttribute('type') || el.tagName.toLowerCase()),
                    text: (el.innerText || el.value || '').trim(),
                    id: el.id || ''
                }))
            })"""
        )
        final_url = self._page.url
        status = int(response.status) if response is not None else None
        html = self._page.content()
        blocked = list(self._blocked)
        canonical_final = canonicalize_url(final_url, origin=self.profile.origin)
        if canonical_final is None:
            blocked.append({"kind": "redirect", "url": final_url})
            canonical_final = canonicalize_url(url, origin=self.profile.origin) or url
        return {
            "url": canonicalize_url(url, origin=self.profile.origin) or url,
            "final_url": canonical_final,
            "status": status,
            "links": list(extracted.get("links") or []),
            "forms": list(extracted.get("forms") or []),
            "buttons": list(extracted.get("buttons") or []),
            "console_errors": list(self._console),
            "duration_ms": duration_ms,
            "redirect_to": None,
            "egress_urls": [
                item["url"] for item in blocked if item.get("kind") == "egress"
            ],
            "html": html,
            "blocked": blocked,
        }

    def _reset_page(self) -> None:
        try:
            self._page.close()
        except Exception:  # noqa: BLE001
            pass
        self._page = self._context.new_page()
        self._page.on("pageerror", self._on_page_error)
        self._page.on("console", self._on_console)
        self._cdp = self._context.new_cdp_session(self._page)
        self._cdp.on("Fetch.requestPaused", self._on_fetch_paused)
        self._cdp.send("Fetch.enable", {"patterns": [{"urlPattern": "*"}]})

    def close(self) -> None:
        try:
            self._context.close()
        finally:
            try:
                self._browser.close()
            finally:
                self._playwright.stop()

    def _on_page_error(self, error: object) -> None:
        self._console.append(str(error))

    def _on_console(self, message: object) -> None:
        msg_type = getattr(message, "type", "")
        if msg_type in {"error", "warning"}:
            text = getattr(message, "text", str(message))
            if text not in self._console:
                self._console.append(str(text))

    def _on_fetch_paused(self, params: dict[str, object]) -> None:
        request = params.get("request") or {}
        request_url = str(request.get("url") or "") if isinstance(request, dict) else ""
        request_id = str(params.get("requestId") or "")
        if canonicalize_url(request_url, origin=self.profile.origin) is None:
            resource = str(params.get("resourceType") or "")
            kind = "redirect" if resource == "Document" else "egress"
            self._blocked.append({"kind": kind, "url": request_url})
            self._cdp.send(
                "Fetch.failRequest",
                {"requestId": request_id, "errorReason": "BlockedByClient"},
            )
            return
        self._cdp.send("Fetch.continueRequest", {"requestId": request_id})


def _require_loopback_origin(origin: str) -> None:
    host = (urlparse(origin).hostname or "").lower()
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise CrawlError("crawl origin must be a loopback address")


def _canonical_origin(origin: str) -> str:
    parsed = urlparse(origin)
    return urlunparse((parsed.scheme.lower(), parsed.netloc, "", "", "", ""))


def _same_origin(parsed, allowed) -> bool:
    if parsed.scheme.lower() != allowed.scheme.lower():
        return False
    if (parsed.hostname or "").lower() != (allowed.hostname or "").lower():
        return False
    return _port(parsed) == _port(allowed)


def _port(parsed) -> int:
    if parsed.port is not None:
        return parsed.port
    return 443 if parsed.scheme.lower() == "https" else 80


def _initial_state(profile: CrawlProfile) -> dict[str, object]:
    frontier = []
    for seed in profile.seeds:
        canonical = canonicalize_url(seed, origin=profile.origin)
        if canonical is None:
            continue
        frontier.append({"url": canonical, "depth": 0})
    return {
        "schema_version": 1,
        "origin": _canonical_origin(profile.origin),
        "frontier": _sorted_frontier(frontier),
        "visited": [],
        "observations": [],
        "map": [],
        "query_variants": {},
        "step": 0,
        "actions": 0,
        "pages": 0,
        "stopped_reason": None,
        "model_calls": 0,
    }


def _sorted_frontier(frontier: object) -> list[dict[str, object]]:
    items = []
    seen: set[str] = set()
    for item in frontier or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "")
        if not url or url in seen:
            continue
        seen.add(url)
        items.append({"url": url, "depth": int(item.get("depth") or 0)})
    items.sort(key=lambda entry: (int(entry["depth"]), str(entry["url"])))
    return items


def _bounds_hit(
    profile: CrawlProfile, state: dict[str, object], started: float
) -> bool:
    limits = profile.limits
    if int(state["pages"]) >= limits.max_pages:
        return True
    if int(state["actions"]) >= limits.max_actions:
        return True
    return time.monotonic() - started >= limits.max_time_s


def _query_allowed(
    profile: CrawlProfile, state: dict[str, object], url: str
) -> bool:
    parsed = urlparse(url)
    path = parsed.path or "/"
    variants = dict(state.get("query_variants") or {})
    seen = list(variants.get(path) or [])
    key = parsed.query
    if key in seen:
        return True
    if len(seen) >= profile.limits.max_query_variants_per_path:
        return False
    seen.append(key)
    variants[path] = seen
    state["query_variants"] = variants
    return True


def _record_page(
    profile: CrawlProfile,
    state: dict[str, object],
    snapshot: dict[str, object],
    *,
    requested: str,
    depth: int,
    step: int,
    artifact_dir: Path,
) -> None:
    final_url = str(snapshot.get("final_url") or requested)
    canonical = canonicalize_url(final_url, origin=profile.origin) or requested
    status = snapshot.get("status")
    duration_ms = int(snapshot.get("duration_ms") or 0)
    page_artifact = _write_artifact(
        artifact_dir,
        step,
        "page",
        {
            "url": canonical,
            "step": step,
            "status": status,
            "duration_ms": duration_ms,
            "html": snapshot.get("html") or "",
        },
    )
    _add_observation(
        state,
        kind="page",
        url=canonical,
        step=step,
        artifact=page_artifact,
        extra={"status": status, "duration_ms": duration_ms, "depth": depth},
    )
    state["pages"] = int(state["pages"]) + 1
    page_map = list(state.get("map") or [])
    page_map.append({"url": canonical, "status": status, "depth": depth})
    page_map.sort(key=lambda item: str(item["url"]))
    # Deduplicate map entries by URL, keeping the first depth.
    deduped: list[dict[str, object]] = []
    seen_urls: set[str] = set()
    for item in page_map:
        url = str(item["url"])
        if url in seen_urls:
            continue
        seen_urls.add(url)
        deduped.append(item)
    state["map"] = deduped

    if isinstance(status, int) and status >= 500:
        artifact = _write_artifact(
            artifact_dir,
            step,
            "http_error",
            {"url": canonical, "step": step, "status": status},
        )
        _add_observation(
            state,
            kind="http_error",
            url=canonical,
            step=step,
            artifact=artifact,
            extra={"status": status, "duration_ms": duration_ms},
        )
    if duration_ms >= profile.limits.slow_ms:
        artifact = _write_artifact(
            artifact_dir,
            step,
            "slow",
            {"url": canonical, "step": step, "duration_ms": duration_ms},
        )
        _add_observation(
            state,
            kind="slow",
            url=canonical,
            step=step,
            artifact=artifact,
            extra={"status": status, "duration_ms": duration_ms},
        )
    for message in snapshot.get("console_errors") or []:
        artifact = _write_artifact(
            artifact_dir,
            step,
            "console",
            {"url": canonical, "step": step, "detail": str(message)},
        )
        _add_observation(
            state,
            kind="console",
            url=canonical,
            step=step,
            artifact=artifact,
            extra={"detail": str(message), "status": status},
            identity_extra=str(message),
        )
    for blocked in snapshot.get("blocked") or []:
        if not isinstance(blocked, dict):
            continue
        kind = str(blocked.get("kind") or "egress")
        blocked_url = str(blocked.get("url") or "")
        obs_kind = (
            "blocked_redirect" if kind == "redirect" else "blocked_egress"
        )
        artifact = _write_artifact(
            artifact_dir,
            step,
            obs_kind,
            {"url": canonical, "step": step, "blocked_url": blocked_url},
        )
        _add_observation(
            state,
            kind=obs_kind,
            url=canonical,
            step=step,
            artifact=artifact,
            extra={"blocked_url": blocked_url, "executed": False},
            identity_extra=blocked_url,
        )
    for form in snapshot.get("forms") or []:
        if not isinstance(form, dict):
            continue
        control_id = str(form.get("id") or form.get("action") or "form")
        artifact = _write_artifact(
            artifact_dir,
            step,
            "form",
            {"url": canonical, "step": step, "form": form, "executed": False},
        )
        _add_observation(
            state,
            kind="form",
            url=canonical,
            step=step,
            artifact=artifact,
            extra={
                "method": str(form.get("method") or "get"),
                "action": str(form.get("action") or ""),
                "control_id": control_id,
                "executed": False,
            },
            identity_extra=control_id,
        )
    for button in snapshot.get("buttons") or []:
        if not isinstance(button, dict):
            continue
        control_id = str(button.get("id") or button.get("text") or "button")
        artifact = _write_artifact(
            artifact_dir,
            step,
            "button",
            {"url": canonical, "step": step, "button": button, "executed": False},
        )
        _add_observation(
            state,
            kind="button",
            url=canonical,
            step=step,
            artifact=artifact,
            extra={
                "text": str(button.get("text") or ""),
                "control_id": control_id,
                "executed": False,
            },
            identity_extra=control_id,
        )


def _enqueue_links(
    profile: CrawlProfile,
    state: dict[str, object],
    snapshot: dict[str, object],
    *,
    depth: int,
) -> None:
    if depth >= profile.limits.max_depth:
        return
    visited = set(state.get("visited") or [])
    frontier = list(state.get("frontier") or [])
    queued = {str(item["url"]) for item in frontier if isinstance(item, dict)}
    base = str(snapshot.get("final_url") or snapshot.get("url") or profile.origin)
    for link in snapshot.get("links") or []:
        canonical = canonicalize_url(
            str(link), origin=profile.origin, base=base
        )
        if canonical is None or canonical in visited or canonical in queued:
            continue
        if not _query_would_fit(profile, state, canonical):
            continue
        frontier.append({"url": canonical, "depth": depth + 1})
        queued.add(canonical)
    state["frontier"] = _sorted_frontier(frontier)


def _query_would_fit(
    profile: CrawlProfile, state: dict[str, object], url: str
) -> bool:
    parsed = urlparse(url)
    path = parsed.path or "/"
    variants = dict(state.get("query_variants") or {})
    seen = list(variants.get(path) or [])
    if parsed.query in seen:
        return True
    queued_for_path = [
        urlparse(str(item["url"])).query
        for item in state.get("frontier") or []
        if isinstance(item, dict) and (urlparse(str(item["url"])).path or "/") == path
    ]
    distinct = set(seen) | set(queued_for_path)
    if parsed.query in distinct:
        return True
    return len(distinct) < profile.limits.max_query_variants_per_path


def _add_observation(
    state: dict[str, object],
    *,
    kind: str,
    url: str,
    step: int,
    artifact: Path,
    extra: dict[str, object],
    identity_extra: str = "",
) -> None:
    obs_id = stable_id("obs", f"{kind}|{url}|{identity_extra}")
    observations = list(state.get("observations") or [])
    if any(item.get("id") == obs_id for item in observations if isinstance(item, dict)):
        return
    record = {
        "id": obs_id,
        "kind": kind,
        "url": url,
        "step": step,
        "artifact": str(artifact),
        **extra,
    }
    observations.append(record)
    observations.sort(key=lambda item: (str(item["kind"]), str(item["url"]), str(item["id"])))
    state["observations"] = observations


def _write_artifact(
    artifact_dir: Path, step: int, kind: str, payload: dict[str, object]
) -> Path:
    path = artifact_dir / f"{step:04d}-{kind}.json"
    publish_bytes_atomically(path, canonical_json_bytes(payload))
    return path


def _persist(state_dir: Path, state: dict[str, object]) -> None:
    publish_bytes_atomically(
        state_dir / _STATE_NAME, canonical_json_bytes(_jsonable(state))
    )


def _jsonable(state: dict[str, object]) -> dict[str, object]:
    payload = dict(state)
    payload["model_calls"] = 0
    return payload


def _result(profile: CrawlProfile, state: dict[str, object]) -> dict[str, object]:
    return {
        "schema_version": 1,
        "origin": _canonical_origin(profile.origin),
        "profile": {
            "locale": profile.locale,
            "timezone_id": profile.timezone_id,
            "viewport_width": profile.viewport_width,
            "viewport_height": profile.viewport_height,
            "seed": profile.seed,
            "limits": asdict(profile.limits),
        },
        "map": list(state.get("map") or []),
        "observations": list(state.get("observations") or []),
        "frontier": list(state.get("frontier") or []),
        "visited": list(state.get("visited") or []),
        "stopped_reason": state.get("stopped_reason") or "complete",
        "model_calls": 0,
        "pages": int(state.get("pages") or 0),
        "actions": int(state.get("actions") or 0),
    }
