"""Deterministic same-origin crawl with a saved frontier.

D5/D6/D7 recommendations, not owner decisions: Linux containerized browser
apps; synthetic local identities; bounded crawl limits. This module makes
zero model calls. Forms and buttons are observed and never submitted.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from .atomic_write import canonical_json_bytes, publish_bytes_atomically

PageLoader = Callable[[str], "CrawlPage"]


@dataclass(frozen=True)
class CrawlPage:
    url: str
    status: int
    links: tuple[str, ...] = ()
    forms: tuple[str, ...] = ()
    buttons: tuple[str, ...] = ()
    console_errors: tuple[str, ...] = ()
    duration_ms: int = 0
    redirect_to: str | None = None


@dataclass
class CrawlState:
    origin: str
    frontier: list[str] = field(default_factory=list)
    seen: list[str] = field(default_factory=list)
    pages: dict[str, dict[str, object]] = field(default_factory=dict)
    edges: list[tuple[str, str]] = field(default_factory=list)
    submitted_forms: int = 0
    model_calls: int = 0


def canonicalize(url: str, origin: str) -> str | None:
    joined = urljoin(origin.rstrip("/") + "/", url)
    parsed = urlparse(joined)
    base = urlparse(origin)
    if parsed.scheme != base.scheme or parsed.netloc != base.netloc:
        return None
    query = urlencode(sorted(parse_qsl(parsed.query, keep_blank_values=True)))
    path = parsed.path or "/"
    return urlunparse((parsed.scheme, parsed.netloc, path, "", query, ""))


def crawl(
    *,
    origin: str,
    seeds: list[str],
    load: PageLoader,
    state_path: Path,
    max_pages: int = 20,
    max_depth: int = 3,
    slow_ms: int = 1000,
    resume: bool = False,
) -> dict[str, object]:
    state = _load_state(state_path, origin) if resume else CrawlState(origin=origin)
    if not resume:
        for seed in seeds:
            canonical = canonicalize(seed, origin)
            if canonical and canonical not in state.frontier:
                state.frontier.append(canonical)
        state.frontier.sort()
    depths = {url: 0 for url in state.frontier}
    evidence: list[dict[str, object]] = []
    while state.frontier and len(state.seen) < max_pages:
        state.frontier.sort()
        current = state.frontier.pop(0)
        if current in state.seen:
            continue
        depth = depths.get(current, 0)
        page = load(current)
        canonical = canonicalize(page.url, origin) or current
        state.seen.append(canonical)
        record = {
            "url": canonical,
            "status": page.status,
            "forms": list(page.forms),
            "buttons": list(page.buttons),
            "console_errors": list(page.console_errors),
            "duration_ms": page.duration_ms,
        }
        state.pages[canonical] = record
        if page.status >= 500:
            evidence.append({"kind": "http_500", "url": canonical, "step": len(state.seen)})
        if page.console_errors:
            evidence.append(
                {
                    "kind": "console",
                    "url": canonical,
                    "step": len(state.seen),
                    "errors": list(page.console_errors),
                }
            )
        if page.duration_ms >= slow_ms:
            evidence.append(
                {"kind": "slow", "url": canonical, "duration_ms": page.duration_ms}
            )
        if page.redirect_to:
            redirected = canonicalize(page.redirect_to, origin)
            if redirected is None:
                evidence.append(
                    {
                        "kind": "cross_origin_redirect",
                        "url": canonical,
                        "target": page.redirect_to,
                    }
                )
            elif redirected not in state.seen and depth < max_depth:
                _enqueue(state, depths, redirected, depth + 1)
        if depth < max_depth:
            for link in page.links:
                nxt = canonicalize(link, origin)
                if nxt is None:
                    continue
                state.edges.append((canonical, nxt))
                if nxt not in state.seen:
                    _enqueue(state, depths, nxt, depth + 1)
        _save_state(state_path, state)
    return {
        "origin": origin,
        "routes": sorted(state.pages),
        "pages": state.pages,
        "edges": sorted(set(state.edges)),
        "evidence": evidence,
        "frontier": list(state.frontier),
        "submitted_forms": state.submitted_forms,
        "model_calls": 0,
        "seen": list(state.seen),
    }


def _enqueue(
    state: CrawlState, depths: dict[str, int], url: str, depth: int
) -> None:
    if url not in state.frontier and url not in state.seen:
        state.frontier.append(url)
        depths[url] = depth


def _save_state(path: Path, state: CrawlState) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    publish_bytes_atomically(
        path,
        canonical_json_bytes(
            {
                "origin": state.origin,
                "frontier": state.frontier,
                "seen": state.seen,
                "pages": state.pages,
                "edges": [list(edge) for edge in state.edges],
                "submitted_forms": state.submitted_forms,
                "model_calls": 0,
            }
        ),
    )


def _load_state(path: Path, origin: str) -> CrawlState:
    if not path.is_file():
        return CrawlState(origin=origin)
    payload = json.loads(path.read_text(encoding="utf-8"))
    return CrawlState(
        origin=str(payload.get("origin") or origin),
        frontier=list(payload.get("frontier") or []),
        seen=list(payload.get("seen") or []),
        pages=dict(payload.get("pages") or {}),
        edges=[tuple(edge) for edge in payload.get("edges") or []],
        submitted_forms=int(payload.get("submitted_forms") or 0),
        model_calls=0,
    )
