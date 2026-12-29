"""lixnov.com: its listing and book pages, and the lncrawl crawler this app installs for it."""
import importlib.util
import sys
import types
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from novel_review import discovery, engine, favorites, site_finder
from novel_review.config import ADAPTERS, load_config
from novel_review.discovery import lixnov
from novel_review.sources_index import SourceIndex

BASE = "https://www.lixnov.com"


def card(num: int, title: str, author: str, status: str) -> str:
    return f"""<article class="book-card">
<a href="/book/{num}/index.html" class="cover cover-book" title="{title}"><span class="cover-ph">{title[0]}</span></a>
<h2 class="book-card-title"><a href="/book/{num}/index.html" title="{title}">{title}</a></h2>
<p class="meta book-card-meta"><span class="book-card-author" title="{author}">{author}</span>
<span class="book-card-sep">·</span> <span class="book-card-status">{status}</span></p></article>"""


LISTING = ('<section class="panel"><div class="book-grid">' + card(3710, "Family Cultivation", "The cat", "Ongoing")
           + card(3703, "God's Eyes", "HideousGrain", "Completed") + card(3710, "Family Cultivation", "The cat", "Ongoing")
           + '</div><a href="/genre/1/?page=2">2</a></section>')
SEARCH = """<article class="book-card"><a href="/book/4545/index.html" class="cover cover-book">
<img src="/files/article/image/4/4545/4545s.jpg" alt="Dragon Doctor"></a>
<h2><a href="/book/4545/index.html">Dragon Doctor</a></h2><p class="meta">Sichuan Boy</p></article>"""


def book_page(rating: str = 'data-avg="0" data-count="0"') -> str:
    return f"""<main><section class="panel novel-info">
<aside class="nf-left-rail"><div class="cover-book"><img src="/files/article/image/1/1916/1916s.jpg"></div></aside>
<h1 class="novel-title">Divine Dragon System</h1>
<div class="rating-line" id="rating-widget" {rating}></div>
<ul class="nf-meta-compact"><li><span>Author:</span> Nine Nine Three</li>
<li><span>Genre:</span> <a href="/genre/1/">Fantasy</a></li>
<li class="nf-epub-under-genre"><span>Download:</span> <a class="epub-link is-locked" href="/book/1916/epub">EPUB</a></li>
<li><span>Updated:</span> 2026-12-22</li></ul>
<div class="nf-tags-footer"><span class="nf-tags-label">Tags</span>
<div class="tags"><span class="tag">Cultivation</span> <span class="tag">System</span></div></div></section>
<div class="latest-bar"><span class="lb-label">Latest chapter</span> <a href="/book/1916/1839340.html">Chapter 4611</a></div>
<div class="tab-pane active" id="tab-desc"><div class="prose">Transform into Divine Dragon.</div></div></main>"""


def test_listing_urls_for_the_ten_genres_and_the_lists():
    assert lixnov.listing_url(BASE, "Fantasy", 1) == f"{BASE}/genre/1/"
    assert lixnov.listing_url(BASE, "sci-fi", 3) == f"{BASE}/genre/6/?page=3"
    assert lixnov.listing_url(BASE, "most-popular", 1) == f"{BASE}/list/popular.html"
    assert lixnov.listing_url(BASE, "completed", 2) == f"{BASE}/list/completed.html?page=2"
    with pytest.raises(ValueError):
        lixnov.listing_url(BASE, "Xianxia", 1)
    assert "lixnov" in ADAPTERS and discovery.base_url("lixnov.com") == BASE
    assert discovery.base_url("novelfull.com") == "https://novelfull.com"


def test_listing_and_search_cards():
    items = lixnov.parse_listing(LISTING, BASE)
    assert [(i.url, i.title, i.author, i.status) for i in items] == [
        (f"{BASE}/book/3710/index.html", "Family Cultivation", "The cat", "ongoing"),
        (f"{BASE}/book/3703/index.html", "God's Eyes", "HideousGrain", "completed"),
    ]
    found = lixnov.parse_listing(SEARCH, BASE)
    assert [(i.url, i.title, i.author, i.status) for i in found] == [
        (f"{BASE}/book/4545/index.html", "Dragon Doctor", "Sichuan Boy", None)]
    assert lixnov.search_url(BASE, "dragon doctor") == f"{BASE}/search/?q=dragon%20doctor"


def test_book_page_and_a_rating_nobody_gave_is_no_rating():
    c = lixnov.parse_novel(book_page(), f"{BASE}/book/1916/index.html")
    assert (c.title, c.author, c.genres, c.tags) == ("Divine Dragon System", "Nine Nine Three", ["Fantasy"],
                                                     ["Cultivation", "System"])
    assert (c.chapters, c.rating, c.votes, c.synopsis) == (4611, None, None, "Transform into Divine Dragon.")
    assert c.last_update.date().isoformat() == "2026-12-22" and c.site == "lixnov.com" and c.status is None
    rated = lixnov.parse_novel(book_page('data-avg="8.4" data-count="12"'), f"{BASE}/book/1916/index.html")
    assert (rated.rating, rated.votes, rated.rating_scale) == (8.4, 12, 10)


def test_discover_asks_www_keeps_the_cards_status_and_passes_over_genres_the_site_lacks():
    asked = []

    class Scraper:
        def get_soup(self, url):
            asked.append(url)
            return LISTING if "/genre/" in url else book_page()

    memo = discovery.Memo()
    got = list(discovery.discover("lixnov.com", "lixnov", ["Xianxia", "Fantasy", "Drama"], scraper=Scraper(), memo=memo))
    assert [c.status for c in got] == ["ongoing", "completed"]      # the book page does not name it
    assert asked == [f"{BASE}/genre/1/", f"{BASE}/book/3710/index.html", f"{BASE}/book/3703/index.html"]
    assert memo.failures == []                                       # an unknown genre is not a failed list


def test_the_site_is_in_the_shipped_config_and_counts_as_downloadable(tmp_path):
    cfg = load_config("config.yaml")
    assert cfg.sites["lixnov.com"].adapter == "lixnov" and cfg.sites["lixnov.com"].rate_limit == 3
    assert "lixnov.com" in favorites._NUMBERED_HOSTS
    index = tmp_path / "_index.json"
    index.write_text('{"crawlers": {"a": {"base_urls": ["https://novelfull.com/"]}}}', encoding="utf-8")
    loaded = SourceIndex.load(index)
    assert loaded.can_download("https://www.lixnov.com/book/1/index.html") and loaded.can_download("novelfull.com/x")
    assert "lixnov.com" in site_finder.candidates(loaded, "en", set())
    assert not SourceIndex.from_data([]).can_download("https://www.lixnov.com/")   # only a loaded index adds it


# --- the crawler file --------------------------------------------------------------------------

def test_install_copies_the_crawler_once_and_again_when_it_changed(tmp_path):
    data = tmp_path / "lncrawl"
    target = data / "sources" / "novel_review" / "lixnov.py"
    assert engine.install_crawlers(data) == [target]
    assert target.read_bytes() == (engine.CRAWLERS_DIR / "lixnov.py").read_bytes()
    assert engine.install_crawlers(data) == []                      # the same file is left alone
    target.write_text("# an older copy", encoding="utf-8")
    assert engine.install_crawlers(data) == [target] and b"LixnovCrawler" in target.read_bytes()
    assert [p.name for p in target.parent.iterdir()] == ["lixnov.py"]   # no temporary file is left


def test_lncrawl_data_folder_is_found_the_way_lncrawl_finds_it(tmp_path):
    assert engine.lncrawl_data_dir({"LNCRAWL_DATA_PATH": str(tmp_path / "x")}) == (tmp_path / "x").absolute()
    home = tmp_path / "home"
    assert engine.lncrawl_data_dir({"APPDATA": str(tmp_path)}, home, windows=True) == tmp_path / "LNCrawl"
    assert engine.lncrawl_data_dir({}, home, windows=True) == home / "LNCrawl"
    assert engine.lncrawl_data_dir({"APPDATA": str(tmp_path)}, home, windows=False) == home / ".lncrawl"


def test_a_crawler_that_cannot_be_installed_does_not_stop_lncrawl(monkeypatch, caplog):
    monkeypatch.undo()                                              # the real _ensure_crawlers, not conftest's
    monkeypatch.setattr(engine, "_crawlers_done", set())

    def fail(where):
        raise PermissionError("read-only")

    monkeypatch.setattr(engine, "install_crawlers", fail)
    engine._ensure_crawlers()
    assert "could not be installed" in caplog.text


@pytest.fixture
def crawler_module(monkeypatch):
    """The crawler file, loaded with a stand-in for lncrawl (which is not installed with the app)."""
    core, exc = types.ModuleType("lncrawl.core"), types.ModuleType("lncrawl.exceptions")

    class LegacyCrawler:
        def __init__(self):
            self.novel_url = self.novel_title = self.novel_author = self.novel_synopsis = ""
            self.novel_cover, self.novel_tags, self.chapters = None, [], []

    class LNException(Exception):
        pass

    core.Chapter, core.LegacyCrawler, exc.LNException = dict, LegacyCrawler, LNException
    for name, mod in (("lncrawl", types.ModuleType("lncrawl")), ("lncrawl.core", core), ("lncrawl.exceptions", exc)):
        monkeypatch.setitem(sys.modules, name, mod)
    spec = importlib.util.spec_from_file_location("lixnov_crawler", Path(engine.CRAWLERS_DIR) / "lixnov.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def chapter_page(texts: list[str], page: int, pages: int) -> str:
    rows = "".join(f'<div class="xb-row r{i}"><div class="xb-cell"><div class="xb-txt">{t}</div></div></div>'
                   f'<div class="xb-gap" aria-hidden="true"></div>' for i, t in enumerate(texts))
    return (f'<div class="panel chapter-text-box"><div class="rd-flow">{rows}</div>'
            f'<p class="chapter-page-status-line meta">Page {page} / {pages}</p></div>')


CATALOG = """<ol class="latest-chapters-list"><li><a href="/book/1916/1839340.html">Chapter 3</a></li></ol>
<ol class="catalog-grid" id="catalog-grid">
<li class="catalog-item"><a href="/book/1916/1818865.html"><span class="ci-no">1.</span>
<span class="ci-name">Chapter 1 &mdash; Chapter 1 - Start the Round</span><span class="ci-date">2026-11-06</span></a></li>
<li class="catalog-item"><a href="/book/1916/1818866.html"><span class="ci-no">2.</span>
<span class="ci-name">Chapter 2 &mdash; The Transformation</span><span class="ci-date">2026-11-06</span></a></li>
<li class="catalog-item"><a href="/book/1916/1839340.html"><span class="ci-no">3.</span>
<span class="ci-name">Chapter 3</span><span class="ci-date">2026-11-06</span></a></li></ol>"""


def make_crawler(module, pages: dict):
    asked = []
    crawler = module.LixnovCrawler()

    def get_soup(url):
        asked.append(url)
        return BeautifulSoup(pages[url], "lxml")

    crawler.get_soup = get_soup
    return crawler, asked


def test_crawler_reads_the_book_and_its_whole_chapter_list(crawler_module):
    crawler, asked = make_crawler(crawler_module, {f"{BASE}/book/1916/index.html": book_page(),
                                                   f"{BASE}/book/1916/catalog.html?sort=asc": CATALOG})
    crawler.novel_url = "https://lixnov.com/book/1916"              # as stored: without www. and index.html
    crawler.read_novel_info()
    assert (crawler.novel_title, crawler.novel_author) == ("Divine Dragon System", "Nine Nine Three")
    assert crawler.novel_cover == f"{BASE}/files/article/image/1/1916/1916s.jpg"
    assert crawler.novel_tags == ["Cultivation", "System"] and crawler.novel_synopsis == "Transform into Divine Dragon."
    assert [(c["id"], c["title"], c["url"]) for c in crawler.chapters] == [
        (1, "Chapter 1 - Start the Round", f"{BASE}/book/1916/1818865.html"),
        (2, "Chapter 2 \u2014 The Transformation", f"{BASE}/book/1916/1818866.html"),
        (3, "Chapter 3", f"{BASE}/book/1916/1839340.html"),
    ]
    assert all(a.startswith(BASE) for a in asked)


def test_crawler_joins_the_pages_of_a_chapter(crawler_module):
    url = f"{BASE}/book/1916/1818865.html"
    crawler, asked = make_crawler(crawler_module, {
        url: chapter_page(["Rumble!", "Rain &amp; <b>thunder</b>."], 1, 3),
        f"{url}?page=2": chapter_page(["Second page."], 2, 3),
        f"{url}?page=3": chapter_page(["The end."], 3, 3),
    })
    body = crawler.download_chapter_body({"url": "https://lixnov.com/book/1916/1818865.html?page=2"})
    assert body == "<p>Rumble!</p><p>Rain &amp; thunder .</p><p>Second page.</p><p>The end.</p>"
    assert asked == [url, f"{url}?page=2", f"{url}?page=3"]


def test_crawler_reads_text_under_other_class_names_and_fails_on_a_page_without_text(crawler_module):
    url = f"{BASE}/book/1916/1818865.html"
    renamed = ('<div class="chapter-text-box"><div class="rd-flow"><div class="q1"><div class="q2">One.</div></div>'
               '<div class="gap"></div><div class="q1"><div class="q2">Two.</div></div></div></div>')
    crawler, _ = make_crawler(crawler_module, {url: renamed})
    assert crawler.download_chapter_body({"url": url}) == "<p>One.</p><p>Two.</p>"
    crawler, _ = make_crawler(crawler_module, {url: "<main><p>Please sign in.</p></main>"})
    with pytest.raises(Exception, match="No chapter text"):
        crawler.download_chapter_body({"url": url})
    assert crawler_module.chapter_title("Chapter 7 \u2014 Chapter 7 - X") == "Chapter 7 - X"
    assert crawler_module.page_count(BeautifulSoup("<p>none</p>", "lxml")) == 1
