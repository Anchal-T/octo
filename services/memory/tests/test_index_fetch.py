"""Downloading a SCIP index that CI already built, so this host never runs Node.

The tests talk to a real HTTP server on the loopback address. Nothing is mocked, so
what is checked is what the network path really does with a good, a missing, a broken
and a hostile response.
"""

import gzip
import json

import pytest

from services.memory.app.index_fetch import IndexFetchError, IndexSource
from services.memory.app.scip import ScipIndex
from services.memory.tests.loopback_server import LoopbackServer

SHA = "a" * 40
SYMBOL = "scip-python python demo 0 `demo.mod`/f()."
INDEX = {
    "metadata": {"project_root": "file:///somewhere/else"},
    "documents": [
        {
            "relative_path": "demo/mod.py",
            "occurrences": [{"range": [0, 4, 5], "symbol": SYMBOL, "symbol_roles": 1}],
        }
    ],
}


def _gz(obj) -> bytes:
    return gzip.compress(json.dumps(obj).encode("utf-8"))


@pytest.fixture
def server():
    srv = LoopbackServer()
    yield srv
    srv.close()


def _dest(tmp_path, sha=SHA):
    return tmp_path / "cache" / sha / "index.json"


def test_it_downloads_unzips_checks_and_stores_the_index(server, tmp_path):
    server.routes[f"/{SHA}.json.gz"] = (200, {}, _gz(INDEX))
    dest = _dest(tmp_path)

    found = IndexSource(server.url).fetch(SHA, dest)

    assert found is True
    assert json.loads(dest.read_text(encoding="utf-8")) == INDEX
    assert SYMBOL in ScipIndex.load(dest, sha=SHA).symbols
    assert list(dest.parent.iterdir()) == [dest], "no temporary file is left behind"


def test_it_sends_a_user_agent_and_asks_for_the_right_path(server, tmp_path):
    server.routes[f"/{SHA}.json.gz"] = (200, {}, _gz(INDEX))

    IndexSource(server.url + "/").fetch(SHA, _dest(tmp_path))

    path, agent = server.seen[0]
    assert path == f"/{SHA}.json.gz"
    assert agent and "agent-team" in agent


def test_a_commit_that_was_not_published_is_reported_not_raised(server, tmp_path):
    dest = _dest(tmp_path)

    assert IndexSource(server.url).fetch(SHA, dest) is False
    assert not dest.exists()
    assert not dest.parent.exists() or list(dest.parent.iterdir()) == []


def test_a_server_error_is_an_error_not_a_missing_index(server, tmp_path):
    server.routes[f"/{SHA}.json.gz"] = (500, {}, b"boom")

    with pytest.raises(IndexFetchError, match="500"):
        IndexSource(server.url).fetch(SHA, _dest(tmp_path))
    assert not _dest(tmp_path).exists()


def test_a_body_that_is_not_gzip_is_refused(server, tmp_path):
    server.routes[f"/{SHA}.json.gz"] = (200, {}, b'{"documents": []}')

    with pytest.raises(IndexFetchError, match="gzip"):
        IndexSource(server.url).fetch(SHA, _dest(tmp_path))
    assert not _dest(tmp_path).exists()


def test_a_truncated_download_is_refused(server, tmp_path):
    server.routes[f"/{SHA}.json.gz"] = (200, {}, _gz(INDEX)[:-8])

    with pytest.raises(IndexFetchError, match="truncated|gzip"):
        IndexSource(server.url).fetch(SHA, _dest(tmp_path))
    assert not _dest(tmp_path).exists()


@pytest.mark.parametrize(
    "payload",
    [[], {"documents": "nope"}, {"documents": [1]}, {"no": "documents"}],
)
def test_valid_gzip_that_is_not_an_index_is_refused(server, tmp_path, payload):
    server.routes[f"/{SHA}.json.gz"] = (200, {}, _gz(payload))

    with pytest.raises(IndexFetchError, match="not a SCIP index"):
        IndexSource(server.url).fetch(SHA, _dest(tmp_path))
    assert not _dest(tmp_path).exists()
    assert not _dest(tmp_path).parent.exists() or not list(
        _dest(tmp_path).parent.iterdir()
    )


def test_json_that_does_not_parse_is_refused(server, tmp_path):
    server.routes[f"/{SHA}.json.gz"] = (200, {}, gzip.compress(b"{not json"))

    with pytest.raises(IndexFetchError, match="not a SCIP index"):
        IndexSource(server.url).fetch(SHA, _dest(tmp_path))


def test_a_decompression_bomb_stops_at_the_size_cap(server, tmp_path):
    """3 MiB of zeros gzips to about 3 KiB; the cap must stop it while it unpacks."""
    bomb = gzip.compress(b"0" * (3 * 1024 * 1024))
    assert len(bomb) < 64 * 1024
    server.routes[f"/{SHA}.json.gz"] = (200, {}, bomb)

    with pytest.raises(IndexFetchError, match="larger than"):
        IndexSource(server.url, max_json_bytes=1024 * 1024).fetch(SHA, _dest(tmp_path))
    assert not _dest(tmp_path).exists()
    assert not _dest(tmp_path).parent.exists() or not list(
        _dest(tmp_path).parent.iterdir()
    )


def test_an_oversized_download_stops_at_the_cap(server, tmp_path):
    server.routes[f"/{SHA}.json.gz"] = (200, {}, b"x" * 200_000)

    with pytest.raises(IndexFetchError, match="larger than"):
        IndexSource(server.url, max_compressed_bytes=100_000).fetch(
            SHA, _dest(tmp_path)
        )


def test_a_slow_server_times_out(server, tmp_path):
    server.routes[f"/{SHA}.json.gz"] = (200, {}, _gz(INDEX), 2.0)

    with pytest.raises(IndexFetchError, match="timed out|time"):
        IndexSource(server.url, timeout=0.3).fetch(SHA, _dest(tmp_path))


def test_a_redirect_to_plain_http_on_another_host_is_refused(server, tmp_path):
    server.routes[f"/{SHA}.json.gz"] = (
        302,
        {"Location": "http://example.com/steal.json.gz"},
        b"",
    )

    with pytest.raises(IndexFetchError, match="redirect"):
        IndexSource(server.url).fetch(SHA, _dest(tmp_path))


def test_a_redirect_to_another_path_on_the_same_host_is_followed(server, tmp_path):
    """GitHub answers a release download with a redirect to its asset host."""
    server.routes[f"/{SHA}.json.gz"] = (302, {"Location": "/blob/1"}, b"")
    server.routes["/blob/1"] = (200, {}, _gz(INDEX))

    assert IndexSource(server.url).fetch(SHA, _dest(tmp_path)) is True


@pytest.mark.parametrize(
    "sha", ["../../etc/passwd", "zz", "", "A" * 40, "abc", "a" * 65, "a/b" + "c" * 10]
)
def test_only_a_lowercase_hex_sha_ever_reaches_the_url_or_the_path(
    server, tmp_path, sha
):
    with pytest.raises(ValueError, match="hexadecimal"):
        IndexSource(server.url).fetch(sha, tmp_path / "x" / "index.json")
    assert server.seen == []


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/x",
        "http://169.254.169.254/latest",
        "ftp://example.com/x",
        "file:///etc/passwd",
        "https://",
        "",
        "not a url",
        "https://example.com/x?token=1",
        "https://example.com/x#frag",
        "https://user:pw@example.com/x",
    ],
)
def test_a_base_url_must_be_https_or_loopback_and_plain(url):
    with pytest.raises(ValueError):
        IndexSource(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/Anchal-T/sqlparse/releases/download/scip-indexes",
        "https://github.com/Anchal-T/sqlparse/releases/download/scip-indexes/",
        "http://127.0.0.1:9000/x",
        "http://localhost:9000",
        "http://[::1]:9000/x",
    ],
)
def test_the_urls_that_are_meant_to_work_are_accepted(url):
    assert IndexSource(url).url_for(SHA).endswith(f"/{SHA}.json.gz")
    assert "//" not in IndexSource(url).url_for(SHA).split("://", 1)[1]
