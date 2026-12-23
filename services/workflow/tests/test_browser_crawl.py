from agentteam_common.browser_crawl import CrawlPage, crawl

ORIGIN = "http://fixture.local"
EXPECTED_ROUTES = ["http://fixture.local/", "http://fixture.local/about"]

# Manual expected route set for this local fixture, not linkding.
FIXTURE_SITE = {
    "http://fixture.local/": CrawlPage(
        url="http://fixture.local/",
        status=200,
        links=("/about", "http://fixture.local/?b=2&a=1", "https://evil.example/x"),
        forms=("search",),
        buttons=("Save",),
    ),
    "http://fixture.local/about": CrawlPage(
        url="http://fixture.local/about",
        status=200,
        links=("/",),
    ),
    "http://fixture.local/?a=1&b=2": CrawlPage(
        url="http://fixture.local/?a=1&b=2",
        status=200,
        links=("/",),
    ),
}


def _loader(pages):
    def load(url: str) -> CrawlPage:
        if url not in pages:
            return CrawlPage(url=url, status=404)
        return pages[url]

    return load


def test_two_fresh_crawls_match_expected_normalized_map(tmp_path):
    first = crawl(
        origin=ORIGIN,
        seeds=["/"],
        load=_loader(FIXTURE_SITE),
        state_path=tmp_path / "a.json",
    )
    second = crawl(
        origin=ORIGIN,
        seeds=["/"],
        load=_loader(FIXTURE_SITE),
        state_path=tmp_path / "b.json",
    )
    assert first["routes"] == second["routes"]
    for route in EXPECTED_ROUTES:
        assert route in first["routes"]
    assert first["model_calls"] == 0
    assert first["submitted_forms"] == 0
    assert all("evil.example" not in edge[1] for edge in first["edges"])


def test_console_500_and_slow_routes_produce_evidence(tmp_path):
    pages = {
        "http://fixture.local/": CrawlPage(
            url="http://fixture.local/",
            status=200,
            links=("/boom", "/slow", "/js"),
        ),
        "http://fixture.local/boom": CrawlPage(
            url="http://fixture.local/boom", status=500
        ),
        "http://fixture.local/slow": CrawlPage(
            url="http://fixture.local/slow", status=200, duration_ms=1500
        ),
        "http://fixture.local/js": CrawlPage(
            url="http://fixture.local/js",
            status=200,
            console_errors=("fixture-console",),
        ),
        "http://fixture.local/out": CrawlPage(
            url="http://fixture.local/out",
            status=302,
            redirect_to="https://evil.example/landing",
        ),
    }
    result = crawl(
        origin=ORIGIN,
        seeds=["/", "/out"],
        load=_loader(pages),
        state_path=tmp_path / "ev.json",
        slow_ms=1000,
    )
    kinds = {item["kind"] for item in result["evidence"]}
    assert {"http_500", "console", "slow", "cross_origin_redirect"} <= kinds
    assert result["submitted_forms"] == 0


def test_resume_from_saved_frontier_without_duplicate_pages(tmp_path):
    state_path = tmp_path / "resume.json"
    loads: list[str] = []

    def load(url: str) -> CrawlPage:
        loads.append(url)
        if len(loads) == 1:
            return CrawlPage(url=url, status=200, links=("/about", "/more"))
        if url.endswith("/about"):
            raise RuntimeError("browser died")
        return CrawlPage(url=url, status=200)

    try:
        crawl(
            origin=ORIGIN,
            seeds=["/"],
            load=load,
            state_path=state_path,
        )
    except RuntimeError:
        pass
    resumed = crawl(
        origin=ORIGIN,
        seeds=["/"],
        load=lambda url: CrawlPage(url=url, status=200, links=("/",)),
        state_path=state_path,
        resume=True,
    )
    assert resumed["seen"].count("http://fixture.local/") == 1
    assert "http://fixture.local/about" in resumed["routes"]
    assert resumed["submitted_forms"] == 0


def test_query_expansion_and_cycles_stop_at_page_cap(tmp_path):
    def load(url: str) -> CrawlPage:
        parsed_page = 0
        if "page=" in url:
            parsed_page = int(url.rsplit("page=", 1)[1])
        nxt = f"/calendar?page={parsed_page + 1}"
        return CrawlPage(url=url, status=200, links=(nxt, "/calendar?page=0"))

    result = crawl(
        origin=ORIGIN,
        seeds=["/calendar?page=0"],
        load=load,
        state_path=tmp_path / "cap.json",
        max_pages=5,
        max_depth=10,
    )
    assert len(result["seen"]) == 5
