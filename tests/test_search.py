from pathlib import Path

import pytest

from novel_review import discovery, engine
from novel_review.config import Site
from novel_review.discovery import lncrawl_search
from novel_review.engine import EngineError, NovelInfo, parse_search
from novel_review.sources_index import SourceIndex
from tests.test_runner import FakeReviewer, World, cand

FIX = Path(__file__).parent / "fixtures"
OUT = (FIX / "search" / "search_apocalypse.txt").read_text(encoding="utf-8")

INDEX = SourceIndex.from_data([
    {"base_urls": ["https://novelbuddy.com/"], "can_search": True, "has_mtl": True},
    {"base_urls": ["https://novelbuddy.io/"], "can_search": True},
    {"base_urls": ["https://novelfrance.fr/"], "can_search": True, "is_disabled": True},
])


def test_parse_search_ignores_error_lines():
    hits = parse_search(OUT)
    assert [h.title for h in hits] == ["Infinite Mana In The Apocalypse",
                                       "Hiding a House in the Apocalypse", "MTL-Apocalypse"]
    assert len(hits[0].urls) == 4 and hits[0].status == "ongoing"
    assert hits[2].status == "completed"


def test_search_passes_options(monkeypatch):
    seen = {}
    monkeypatch.setattr(engine, "_run", lambda args, exe, timeout: seen.setdefault("a", args) and OUT)
    assert len(engine.search("apocalypse", limit=3, concurrency=7)) == 3
    assert seen["a"] == ["search", "apocalypse", "--limit", "3", "--concurrency", "7"]


def test_search_candidates_use_index_and_info():
    infos = []

    def info(url):
        infos.append(url)
        if "hiding" in url:
            raise EngineError("boom")
        return NovelInfo(title="T " + url[-5:], url=url, authors="A", synopsis="<p>Hello &amp; bye</p>",
                         tags=["zombie"], chapter_count=120)

    cs = lncrawl_search.search_candidates("apocalypse", INDEX, limit=5,
                                          search_fn=lambda q, **kw: parse_search(OUT), info_fn=info)
    # novelfrance.fr is disabled, never tried; the failing novel is dropped after its one fallback
    assert not any("novelfrance" in u for u in infos)
    assert [c.site for c in cs] == ["novelbuddy.com", "novelbuddy.com"]
    c = cs[0]
    assert (c.rating, c.votes, c.synopsis, c.chapters, c.status) == (None, None, "Hello & bye", 120, "ongoing")
    assert c.has_mtl and c.tags == ["zombie"]


def test_run_searches_keywords_only_when_enabled(world):
    world.cfg.categories["apocalypse"].keywords = ["zombie"]
    world.cfg.sites = {}
    found = cand("Zombie Dawn", "x", rating=None, host="novelbuddy.com")
    found.rating = found.votes = None
    calls = []

    def search(kw, index=None, limit=5, concurrency=None):
        calls.append((kw, limit, concurrency))
        return [found]

    world.run({"apocalypse": 1}, FakeReviewer(), search_fn=search)
    assert calls == []
    world.cfg.search.enabled = True
    world.cfg.search.per_query_limit = 4
    summary = world.run({"apocalypse": 1}, FakeReviewer(), search_fn=search)
    assert calls == [("zombie", 4, 15)]
    assert summary.downloaded == ["Zombie Dawn"]


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, [])
    yield w
    w.state.close()


def test_sites_option_restricts_hosts(world):
    world.cfg.sites = {"novelfull.com": Site(adapter="novelfull"),
                       "freewebnovel.com": Site(adapter="freewebnovel")}
    hosts = []

    def disc(host, adapter, genres, pages=1, limit=None, start_page=1, skip=None):
        hosts.append(host)
        return []

    world.run({"fantasy": 1}, FakeReviewer(), discover=disc, sites=["www.FreeWebNovel.com"])
    assert hosts == ["freewebnovel.com"]


def test_discover_works_for_unlisted_sister_host():
    html = (FIX / "discovery" / "novelfull_genre.html").read_text(encoding="utf-8")
    novel = (FIX / "discovery" / "novelfull_novel.html").read_text(encoding="utf-8")

    class Fake:
        def __init__(self):
            self.urls = []

        def get_soup(self, url):
            self.urls.append(url)
            return discovery.soup(novel if "/genre/" not in url and "most-popular" not in url
                                  and "list" not in url else html)

    fake = Fake()
    got = list(discovery.discover("novelbin.example", "novelfull", ["Fantasy"], limit=1, scraper=fake))
    assert got and got[0].site == "novelbin.example"
    assert fake.urls[0].startswith("https://novelbin.example/")


def test_search_candidates_try_every_mirror_until_one_works():
    index = SourceIndex.from_data([{"base_urls": [
        "https://novelbuddy.com/", "https://novelbuddy.io/", "https://novelbuddy.me/",
        "https://novelfrance.fr/"]}])
    tried = []

    def info(url):
        tried.append(url)
        if "novelbuddy" in url:
            raise EngineError("404")
        return NovelInfo(title="T", url=url, chapter_count=10)

    hits = parse_search(OUT)[:1]   # one hit: three novelbuddy mirrors, then novelfrance.fr
    cs = lncrawl_search.search_candidates("apocalypse", index, search_fn=lambda q, **kw: hits,
                                          info_fn=info)
    assert len(tried) == 4 and [c.site for c in cs] == ["novelfrance.fr"]


def test_default_index_path_prefers_the_newest_installed_index(tmp_path):
    import os

    from novel_review.sources_index import default_index_path
    home, local = tmp_path / "home", tmp_path / "local"
    assert default_index_path(home, {"LOCALAPPDATA": str(local)}) is None
    old = home / ".lncrawl" / "sources" / "_index.json"
    new = (local / "pipx" / "pipx" / "venvs" / "lightnovel-crawler" / "Lib" / "site-packages"
           / "sources" / "_index.json")
    for f, mtime in ((old, 1_000_000), (new, 2_000_000)):
        f.parent.mkdir(parents=True)
        f.write_text("[]", encoding="utf-8")
        os.utime(f, (mtime, mtime))
    assert default_index_path(home, {"LOCALAPPDATA": str(local)}) == new
    assert default_index_path(home, {}) == old
    custom = tmp_path / "px" / "venvs" / "lightnovel-crawler" / "lib" / "python3.13" / "site-packages" / "sources"
    custom.mkdir(parents=True)
    (custom / "_index.json").write_text("[]", encoding="utf-8")
    assert default_index_path(home, {"PIPX_HOME": str(tmp_path / "px")}) == custom / "_index.json"


def test_run_uses_the_default_index_when_config_has_none(world, tmp_path, monkeypatch):
    import json

    from novel_review import runner
    idx = tmp_path / "_index.json"
    idx.write_text(json.dumps([{"base_urls": ["https://only-here.example/"]}]), encoding="utf-8")
    monkeypatch.setattr(runner, "default_index_path", lambda: idx)
    world.cfg.categories["apocalypse"].keywords = ["zombie"]
    world.cfg.sites = {}
    world.cfg.search.enabled = True
    seen = []
    summary = world.run({"apocalypse": 1}, FakeReviewer(),
                        search_fn=lambda kw, index=None, **k: seen.append(index) or [])
    assert seen[0].can_download("https://only-here.example/n/1") and not summary.errors
    monkeypatch.setattr(runner, "default_index_path", lambda: None)
    summary = world.run({"apocalypse": 1}, FakeReviewer(),
                        search_fn=lambda kw, index=None, **k: [])
    assert any("lncrawl_index" in e for e in summary.errors)
