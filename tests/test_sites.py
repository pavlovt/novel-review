"""Sites: switched off and on, their books moved elsewhere, and new ones found."""
import time
from types import SimpleNamespace as NS

import pytest
import yaml
from fastapi.testclient import TestClient

from novel_review import engine, redirect, runner, site_finder
from novel_review.config import ConfigError, Site, add_site, parse_config, set_site_enabled
from novel_review.dedup import normalize_url
from novel_review.discovery import madara
from novel_review.filters import Candidate
from novel_review.site_finder import Result
from novel_review.site_health import plain
from novel_review.sources_index import SourceIndex
from novel_review.state import State
from novel_review.web import create_app
from tests.test_runner import FANTASY, FakeReviewer, World, cand

TEXT = """categories: {fantasy: {genres: [Fantasy]}}
sites:
  novelfull.com:   {adapter: novelfull, preferred: 1}   # best
  dead.com:
    # a note
    adapter: novelcool
    preferred: 5
  "quoted.com": {}
  # not enabled: other.com
filters: {min_chapters: 4}
"""


def parsed(text):
    return parse_config(yaml.safe_load(text))


@pytest.mark.parametrize("nl", ["\n", "\r\n"])
@pytest.mark.parametrize("host", ["novelfull.com", "dead.com", "quoted.com"])
def test_a_site_is_switched_off_and_on_in_the_text(host, nl):
    text = TEXT.replace("\n", nl)
    off = set_site_enabled(text, host, False)
    cfg = parsed(off)
    assert host in cfg.off_sites and host not in cfg.sites and len(cfg.sites) == 2
    assert cfg.off_sites[host].preferred == parsed(text).sites[host].preferred
    assert "# best" in off and "# not enabled: other.com" in off and off.count("\n") == off.count(nl)
    on = parsed(set_site_enabled(off, host, True))
    assert host in on.sites and not on.off_sites


def test_sites_text_problems_are_told():
    with pytest.raises(ConfigError, match="not in the"):
        set_site_enabled(TEXT, "nowhere.com", False)
    with pytest.raises(ConfigError, match="one line"):
        set_site_enabled("sites: {a.com: {}}\n", "a.com", False)
    with pytest.raises(ConfigError, match="cannot be added|can be added"):
        add_site(TEXT, "evil.com: {}\nx", "madara")
    with pytest.raises(ConfigError, match="enabled: must be"):
        parsed(TEXT.replace("preferred: 1", "enabled: maybe"))


def test_a_site_is_added_after_the_others():
    text = add_site(TEXT, "new-site.net", "madara")
    assert parsed(text).sites["new-site.net"].adapter == "madara" and parsed(text).filters.min_chapters == 4
    assert parsed(add_site("categories: {fantasy: {genres: [F]}}\nsites:\n  a.com: {}", "b.com", "madara")).sites.keys() == {"a.com", "b.com"}


# moving books -------------------------------------------------------------------------------
def book(host, title="Epic Of Caterpillar", author="PancakesWitch", chapters=2700):
    return Candidate(url=f"https://{host}/{title.replace(' ', '-').lower()}.html", title=title, author=author,
                     chapters=chapters, synopsis="A caterpillar.")


CFG = parsed("""categories: {fantasy: {genres: [Fantasy]}}
sites:
  dead.com: {adapter: novelcool}
  b.com: {adapter: readnovelfull, preferred: 2}
  a.com: {adapter: novelfull, preferred: 1}
""")


def finder(books):
    return {"search": lambda host, adapter, title: [NS(url=b.url, title=b.title) for b in books if b.site == host],
                "fetch": lambda url, adapter: next(b for b in books if b.url == url)}


def row_of(st, host="dead.com", state="approved", **kw):
    b = book(host, **kw)
    nid = st.add_novel(url=normalize_url(b.url), source_url=b.url, site=host, title=b.title, author=b.author, chapters=b.chapters)
    st.set_state(nid, state)
    return nid


def test_the_copy_on_the_preferred_site_is_found_and_wrong_ones_are_not(tmp_path):
    with State(tmp_path / "t.db") as st:
        row = st.get_novel(row_of(st))
    assert redirect.find_copy(CFG, row, **finder([book("b.com"), book("a.com")])).site == "a.com"
    assert redirect.find_copy(CFG, row, skip={"a.com"}, **finder([book("b.com"), book("a.com")])).site == "b.com"
    for wrong in (book("a.com", author="Someone Else"), book("a.com", chapters=900), book("a.com", title="Epic Of Cats")):
        assert redirect.find_copy(CFG, row, **finder([wrong])) is None

    def broken(*a):
        raise OSError("down")
    assert redirect.find_copy(CFG, row, search=broken) is None


def test_a_moved_book_keeps_its_reviews_and_swaps_with_a_known_copy(tmp_path):
    with State(tmp_path / "t.db") as st:
        nid, other = row_of(st), row_of(st, "a.com", "candidate")
        st.set_stage(nid, "review", "pass", "good")
        st.set_stage(nid, "error", "hold", "x", {"attempts": 3})
        ok, what = redirect.redirect(st, CFG, st.get_novel(nid), lambda *a, **k: book("a.com", chapters=2939))
        assert ok and "now from a.com (2939 chapters)" in what
        new = st.get_novel(nid)
        assert (new["url"], new["site"], new["chapters"], new["state"]) == (
            "a.com/epic-of-caterpillar.html", "a.com", 2939, "approved")
        assert new["source_url"].startswith("https://a.com/") and st.get_stage(nid, "review") and not st.get_stage(nid, "error")
        assert st.get_novel(other)["site"] == "dead.com"


def test_a_copy_you_already_have_is_left_alone(tmp_path):
    with State(tmp_path / "t.db") as st:
        nid, _ = row_of(st), row_of(st, "a.com", "inbox")
        ok, what = redirect.redirect(st, CFG, st.get_novel(nid), lambda *a, **k: book("a.com"))
        assert not ok and "already have it" in what and st.get_novel(nid)["site"] == "dead.com"


def test_only_books_that_need_the_site_are_moved(tmp_path):
    with State(tmp_path / "t.db") as st:
        need = [row_of(st, title="One"), row_of(st, title="Two", state="read")]
        row_of(st, title="Three", state="candidate")
        have = row_of(st, title="Four", state="inbox")
        st.set_file_path(have, "x.epub")
        assert [b["id"] for b in redirect.books_of(st, "dead.com")] == need


def test_a_run_moves_an_accepted_book_when_its_site_dies(tmp_path, monkeypatch):
    w = World(tmp_path, [])
    w.cfg.sites["gone.com"] = Site(adapter="novelcool")
    nid = w.state.add_novel(url="gone.com/x.html", source_url="https://gone.com/x.html", site="gone.com",
                            title=FANTASY[0], genres=["Fantasy"])
    w.state.set_state(nid, "approved")
    w.state.set_stage(nid, "stage1", "pass", "", {"category": "fantasy"})
    monkeypatch.setattr(redirect, "find_copy", lambda *a, **k: cand(FANTASY[0], "Fantasy"))
    monkeypatch.setattr(redirect.redirect, "__defaults__", (None,))
    real, urls = w.download, []

    def download(url, out_dir, rate_limit=None):
        urls.append(url)
        if "gone.com" in url:
            raise engine.EngineError("transport failure (CertificateVerifyError)")
        return real(url, out_dir, rate_limit)

    ctrl = runner.RunControl()
    s = w.run({"fantasy": 1}, FakeReviewer(), download=download, control=ctrl)
    assert s.downloaded == [FANTASY[0]] and len(urls) == 2 and "novelfull.com" in urls[1]
    assert any("now from novelfull.com" in t for _, t in ctrl.snapshot()["events"])


def test_a_run_never_opens_a_site_that_is_off(tmp_path, monkeypatch):
    w = World(tmp_path, [])
    w.cfg.off_sites["off.com"] = Site(adapter="novelcool", enabled=False)
    ids = []
    for i, state in enumerate(("candidate", "approved")):
        ids.append(w.state.add_novel(url=f"off.com/{i}.html", source_url=f"https://off.com/{i}.html", site="off.com",
                                     title=FANTASY[i], genres=["Fantasy"]))
        w.state.set_state(ids[i], state)
    monkeypatch.setattr(redirect, "find_copy", lambda *a, **k: cand(FANTASY[1], "Fantasy"))
    real_sample, real_download, urls = w.sample, w.download, []

    def sample(url, *a, **k):
        urls.append(url)
        return real_sample(url, *a, **k)

    def download(url, *a, **k):
        urls.append(url)
        return real_download(url, *a, **k)

    ctrl = runner.RunControl()
    w.sample = sample
    s = w.run({"fantasy": 2}, FakeReviewer(), download=download, control=ctrl)
    assert s.downloaded == [FANTASY[1]] and urls and not any("off.com" in u for u in urls)
    assert w.state.get_novel(ids[0])["state"] == "candidate" and not w.state.get_stage(ids[0], "error")
    assert not ctrl.snapshot()["problems"]


# finding sites -------------------------------------------------------------------------------
LISTING = "".join(f'<div class="c-tabs-item__content"><div class="post-title"><h3><a href="/novel/b{i}/">Book {i}</a></h3></div></div>'
                  for i in range(4))
NOVEL = """<div class="post-title"><h1><span>HOT</span> Book 0</h1></div><span id="averagerate">4.5</span><span id="countrate">7</span>
<div class="post-content_item"><div class="summary-heading">Author(s)</div><div class="summary-content"><a>Ann</a></div></div>
<div class="post-content_item"><div class="summary-heading">Genre(s)</div><div class="summary-content"><a>Fantasy</a><a>Comedy</a></div></div>
<div class="post-content_item"><div class="summary-heading">Alternative</div><div class="summary-content">N/A</div></div>
<div class="description-summary"><div class="summary__content">A story.</div></div>
<li class="wp-manga-chapter"><a>Chapter 120</a></li><li class="wp-manga-chapter"><a>Chapter 9</a></li>"""


def test_madara_pages_are_read():
    items = madara.parse_listing(LISTING, "https://m.com")
    assert [i.url for i in items][:1] == ["https://m.com/novel/b0/"] and len(items) == 4
    c = madara.parse_novel(NOVEL, "https://m.com/novel/b0/")
    assert (c.title, c.author, c.genres, c.chapters, c.rating, c.votes, c.alt_names) == (
        "Book 0", "Ann", ["Fantasy", "Comedy"], 120, 4.5, 7, [])
    assert "genre%5B%5D=sci-fi" in madara.listing_url("https://m.com", "Sci-fi", 2) and "/page/2/" in madara.listing_url("b", "x", 2)


class Pages:
    last_url = ""

    def __init__(self, base):
        self.base = base

    def get_soup(self, url):
        if "wp-manga" in url:
            return LISTING
        if "/novel/" in url:
            return NOVEL
        if url == self.base:
            return "<html></html>"
        raise OSError("404")


def sampler(count=120, text="word " * 200, fails=0):
    left = [fails]

    def sample(url, first, last, timeout):
        if left[0]:
            left[0] -= 1
            raise engine.EngineError("no output file reported")
        return NS(chapter_count=count), [NS(text=text), NS(text=text)]
    return sample


def test_a_site_that_works_is_found_and_tells_its_layout():
    r = site_finder.check("m.com", make=Pages, sample=sampler())
    assert (r.ok, r.adapter, r.example, r.chapters) == (True, "madara", "Book 0", 120)
    assert site_finder.check("m.com", make=Pages, sample=sampler(fails=1)).ok       # one bad book is not a bad site


@pytest.mark.parametrize("kw, why", [({"sample": sampler(count=40)}, "only 40 of 120"),
                                     ({"sample": sampler(text="x")}, "no text to read"),
                                     ({"sample": sampler(fails=9)}, "cannot be downloaded"),
                                     ({"sample": sampler(), "adapters": ("novelfull",)}, "cannot read")])
def test_a_site_that_does_not_work_says_why(kw, why):
    r = site_finder.check("m.com", make=Pages, **kw)
    assert not r.ok and why in r.why


def test_a_site_that_moved_to_another_address_is_not_offered():
    r = site_finder.check("m.com", make=lambda b: NS(get_soup=lambda u: "", last_url="https://www.other.com/"), sample=sampler())
    assert r.why == "it is now other.com"


def test_only_downloadable_sites_of_the_language_are_tested():
    idx = SourceIndex.from_data([{"base_urls": ["https://a.com/"], "language": "en"}, {"base_urls": ["https://novgo.net/"], "language": "en"},
                                 {"base_urls": ["https://mtl.com/"], "language": "en", "has_mtl": True}, {"base_urls": ["https://off.com/"], "language": "en", "is_disabled": True},
                                 {"base_urls": ["https://ru.com/"], "language": "ru"}, {"base_urls": ["https://known.com/"], "language": "en"}])
    assert site_finder.candidates(idx, "en", {"www.known.com"}) == ["novgo.net", "a.com"]


# the page -------------------------------------------------------------------------------------
@pytest.fixture
def web(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text(TEXT, encoding="utf-8")
    app = create_app(tmp_path / "t.db", path)
    return NS(client=TestClient(app), path=path, db=tmp_path / "t.db", jobs=app.state.site_jobs)


def finish(web):
    for _ in range(200):
        if not web.jobs.running():
            return
        time.sleep(0.02)
    raise AssertionError("still running")


def test_the_page_turns_a_site_off_and_moves_its_books(web, monkeypatch):
    with State(web.db) as st:
        nid = row_of(st)
    monkeypatch.setattr(redirect, "find_copy", lambda *a, **k: book("novelfull.com"))
    page = web.client.get("/config").text
    assert "Turn off and move its books" in page and "Find new sites" in page
    web.client.post("/config/sites/switch", data={"host": "dead.com", "move": "1"})
    finish(web)
    assert "dead.com" in parsed(web.path.read_text(encoding="utf-8")).off_sites
    with State(web.db) as st:
        assert st.get_novel(nid)["site"] == "novelfull.com"
    assert "now from novelfull.com" in web.client.get("/config").text
    web.client.post("/config/sites/switch", data={"host": "dead.com", "on": "1"})
    assert "dead.com" in parsed(web.path.read_text(encoding="utf-8")).sites


def test_the_page_adds_only_a_site_that_was_found(web):
    assert "not among the sites found" in web.client.post("/config/sites/add", data={"host": "m.com"}).text
    web.jobs.start("find", "en", lambda job: site_finder.test_all(
        job, {"m.com": (), "bad.com": ()}, "Fantasy",
        lambda h, *a, **k: Result(h, h == "m.com", "it is closed", "madara", "Book 0", 120)))
    finish(web)
    page = web.client.get("/config").text
    assert "Book 0 (120 chapters)" in page and "bad.com: it is closed" in page
    assert "m.com added" in web.client.post("/config/sites/add", data={"host": "m.com"}).text
    assert parsed(web.path.read_text(encoding="utf-8")).sites["m.com"].adapter == "madara"
    assert "already in the configuration" in web.client.post("/config/sites/add", data={"host": "m.com"}).text


def test_a_second_job_waits_and_stop_ends_the_first(web):
    web.jobs.start("find", "en", lambda job: job.stopping.wait(5))
    assert "wait until" in web.client.post("/config/sites/move", data={"host": "dead.com"}).text
    assert web.client.get("/run-active").json()["active"] is True
    web.client.post("/config/sites/stop")
    finish(web)
    assert "HX-Refresh" in web.client.get("/config/sites/job").headers


@pytest.mark.parametrize("error, words", [
    ("no detection layer for https://a.com: gave up after 1 attempts; transport failure (DNSError) [stop]", "does not exist"),
    ("no detection layer for https://a.com: gave up after 1 attempts; transport failure (Timeout) [stop]", "does not answer"),
    ("L3 Managed JavaScript challenge for https://a.com: gave up after 1 attempts; challenge served", "blocks programs"),
    ("no detection layer for https://a.com: gave up after 1 attempts; upstream error (HTTP 502)", "with an error")])
def test_why_a_site_fails_is_said_in_plain_words(error, words):
    assert words in plain(error)
