"""What a run takes up and leaves behind: stored books of other sites or of the other language are
left alone, temp folders of aborted downloads are removed, and the site's discovery settings
(free_only, rate_limit) reach discovery."""
import functools
import threading
from pathlib import Path

import pytest

from novel_review import adding, discovery, library, runner, russian_sources
from novel_review.config import Site
from novel_review.filters import Candidate
from tests.test_runner import FakeReviewer, World, cand
from tests.test_russian import RuWorld, _epub, ru_book


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, [])
    yield w
    w.state.close()


@pytest.fixture
def ru_world(tmp_path):
    w = RuWorld(tmp_path, [])
    yield w
    w.state.close()


def _stored(world, c, state="candidate"):
    nid = adding.store(world.state, c)
    if state != "candidate":
        world.state.set_state(nid, state, "AI 8.0")
    return nid


# --- the site filter and the language of stored books (finding 8) ------------------------------

def test_a_site_limited_run_leaves_stored_books_of_other_sites_alone(world):
    world.cfg.sites = {"novelfull.com": Site(adapter="novelfull"),
                       "freewebnovel.com": Site(adapter="freewebnovel")}
    other_cand = _stored(world, cand("Dragon Throne Saga", "Fantasy", 9.5))
    other_appr = _stored(world, cand("Silver Moon Cultivator", "Fantasy", 9.4), "approved")
    mine = _stored(world, cand("Iron Mountain Sect", "Fantasy", 9.0, host="freewebnovel.com"))
    rv = FakeReviewer()
    s = world.run({"fantasy": 3}, rv, sites=["freewebnovel.com"])
    assert rv.reviewed == ["Iron Mountain Sect"]
    assert world.downloads == ["https://freewebnovel.com/iron-mountain-sect.html"]
    assert world.state.get_novel(other_cand)["state"] == "candidate"
    assert world.state.get_novel(other_appr)["state"] == "approved"
    assert world.state.get_novel(mine)["state"] == "inbox" and s.quotas["fantasy"] == (1, 3)
    # without the limit, the next run takes them up
    rv2 = FakeReviewer()
    world.run({"fantasy": 3}, rv2)
    assert rv2.reviewed == ["Dragon Throne Saga"]
    assert world.state.get_novel(other_appr)["state"] == "inbox"


def test_an_english_run_does_not_take_up_stored_russian_books(world):
    ru_cand = _stored(world, cand("Russian Look Alike", "Fantasy", 9.5, host="author.today"))
    ru_appr = _stored(world, cand("Russian Approved", "Fantasy", 9.5, host="author.today"), "approved")
    en_cand = _stored(world, cand("Dragon Throne Saga", "Fantasy", 9.0))
    rv = FakeReviewer()
    world.run({"fantasy": 3}, rv)
    assert rv.reviewed == ["Dragon Throne Saga"] and world.state.get_novel(en_cand)["state"] == "inbox"
    assert world.state.get_novel(ru_cand)["state"] == "candidate"
    assert world.state.get_novel(ru_appr)["state"] == "approved"
    assert not any("author.today" in u for u in world.downloads)


def test_a_russian_run_does_not_take_up_stored_english_books(ru_world, monkeypatch):
    def download_russian(cfg, row, download_fn, tmp, cache_dir=None, get=None):
        tmp.mkdir(parents=True, exist_ok=True)
        f = tmp / "b.epub"
        f.write_bytes(_epub())
        return f

    monkeypatch.setattr(russian_sources, "download_russian", download_russian)
    looks_russian = ru_book("Чужая Книга", "Олег Смирнов")
    en = Candidate(**{**looks_russian.__dict__, "url": "https://novelfull.com/chuzhaya-kniga.html", "site": ""})
    en_id = adding.store(ru_world.state, en)
    assert "fantasy-ru" in runner.matching_categories(Candidate.from_row(ru_world.state.get_novel(en_id)),
                                                      ru_world.cfg)          # it would be taken up
    ru_id = adding.store(ru_world.state, ru_book("Дракон Севера", "Пётр Иванов"))
    rv = FakeReviewer()
    ru_world.run({"fantasy-ru": 2}, rv)
    assert rv.reviewed == ["Дракон Севера"] and ru_world.state.get_novel(ru_id)["state"] == "inbox"
    assert ru_world.state.get_novel(en_id)["state"] == "candidate"


# --- temp folders of downloads (finding 15) ------------------------------------------------------

def test_a_run_sweeps_leftover_temp_folders_of_its_language_only(world):
    inbox = library.inbox_dir(world.cfg)
    (inbox / ".tmp-5").mkdir()
    (inbox / ".tmp-5" / "part.html").write_text("x")
    (inbox / "2026-12-01 fantasy 3").mkdir()
    (inbox / "2026-12-01 fantasy 3" / ".tmp-6").mkdir()          # not directly in the inbox
    (inbox / ".tmp-x.epub").write_bytes(b"epub")                  # a file, not a temp folder
    (inbox / ".tmp-notes").mkdir()                               # not a novel id
    ru_tmp = library.inbox_dir(world.cfg, "ru") / ".tmp-7"         # the other language's run may own it
    ru_tmp.mkdir()
    world.run({"fantasy": 1}, FakeReviewer())
    assert not (inbox / ".tmp-5").exists()
    assert (inbox / "2026-12-01 fantasy 3" / ".tmp-6").is_dir() and (inbox / ".tmp-x.epub").is_file()
    assert (inbox / ".tmp-notes").is_dir() and ru_tmp.is_dir()


def test_sweep_tmp_counts_and_tolerates_a_missing_inbox(world):
    assert library.sweep_tmp(world.cfg) == 0                     # no inbox yet: nothing to do
    assert not (Path(world.cfg.download.library_dir) / "en").exists()
    inbox = library.inbox_dir(world.cfg)
    (inbox / ".tmp-1").mkdir()
    (inbox / ".tmp-22").mkdir()
    assert library.sweep_tmp(world.cfg) == 2 and not list(inbox.iterdir())


class Abort(BaseException):
    """Stands in for Ctrl+C or the app shutting down mid-run."""


def test_an_aborted_run_removes_the_temp_folders_of_its_downloads(world):
    started, release = threading.Event(), threading.Event()
    tmps = []

    def download(url, out_dir, rate_limit=None):
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "chapter-1.html").write_text("half a book")
        tmps.append(out_dir)
        started.set()
        release.wait(10)
        return out_dir / "book.epub"

    class Reviewer(FakeReviewer):
        def screen(self, title, synopsis, category):
            if title == "Silver Moon Cultivator":       # the first book is downloading by now
                assert started.wait(10)
                raise Abort()
            return super().screen(title, synopsis, category)

    world.books = [cand("Dragon Throne Saga", "Fantasy", 9.5),
                   cand("Silver Moon Cultivator", "Fantasy", 9.0, host="freewebnovel.com")]
    try:
        with pytest.raises(Abort):
            world.run({"fantasy": 2}, Reviewer(), download=download)
        assert tmps and not tmps[0].exists()
        assert not world.lock.exists()
    finally:
        release.set()


def test_download_now_removes_its_own_temp_folder_only(world):
    nid = _stored(world, cand("Dragon Throne Saga", "Fantasy"))
    inbox = library.inbox_dir(world.cfg)
    (inbox / ".tmp-999").mkdir()                     # another book's: not this download's to remove
    runner.download_now(world.state, world.cfg, nid, world.download, lock_path=world.lock)
    assert not (inbox / f".tmp-{nid}").exists() and (inbox / ".tmp-999").is_dir()
    assert world.state.get_novel(nid)["state"] == "inbox"


# --- the site's discovery settings reach discovery (audit 3.3) -----------------------------------

def test_the_real_discover_gets_free_only_and_rate_limit_from_the_site(world):
    calls = []

    @functools.wraps(discovery.discover)          # the real signature, as inspect sees it
    def spy(*a, **kw):
        calls.append(kw)
        return []

    world.cfg.sites = {"novelfull.com": Site(adapter="novelfull", free_only=True, rate_limit=0.5),
                       "freewebnovel.com": Site(adapter="freewebnovel")}
    world.run({"fantasy": 1}, FakeReviewer(), discover=spy)
    by_free = sorted(calls, key=lambda kw: "free_only" in kw)
    assert by_free[0].keys() == {"pages", "limit", "start_page", "skip", "memo"}   # freewebnovel: defaults
    assert by_free[1]["free_only"] is True and by_free[1]["rate_limit"] == 0.5


def test_the_real_discover_paces_a_run_by_the_site_rate_limit(world, monkeypatch):
    now, sleeps = [0.0], []
    monkeypatch.setattr(discovery, "_monotonic", lambda: now[0])
    monkeypatch.setattr(discovery, "_sleep", lambda s: (sleeps.append(s), now.__setitem__(0, now[0] + s)))
    from tests.test_discovery import FakeScraper
    monkeypatch.setattr(discovery, "make_scraper",
                        lambda base: FakeScraper("novelfull_genre.html", "novelfull_novel.html"))
    world.cfg.sites = {"novelfull.com": Site(adapter="novelfull", rate_limit=0.25)}
    world.run({"fantasy": 1}, FakeReviewer(), discover=discovery.discover, limit=2)
    assert sleeps and set(sleeps) == {4.0}


def test_a_fake_discover_with_a_fixed_signature_still_works(world):
    world.books = [cand("Dragon Throne Saga", "Fantasy")]
    world.cfg.sites = {"novelfull.com": Site(adapter="novelfull", free_only=True, rate_limit=0.5)}
    s = world.run({"fantasy": 1}, FakeReviewer())       # World.discover takes neither keyword
    assert s.downloaded == ["Dragon Throne Saga"] and not s.errors


def test_a_discover_with_kwargs_gets_both(world):
    seen = []
    world.cfg.sites = {"novelfull.com": Site(adapter="novelfull", free_only=True, rate_limit=0.5)}
    world.run({"fantasy": 1}, FakeReviewer(),
              discover=lambda host, adapter, genres, **kw: seen.append(kw) or [])
    assert seen and seen[0]["free_only"] is True and seen[0]["rate_limit"] == 0.5


def test_a_run_gives_every_call_for_a_site_the_same_memo(world):
    memos = []

    @functools.wraps(discovery.discover)
    def spy(host, adapter, genres, **kw):
        memos.append((host, kw["memo"]))
        return []

    world.cfg.sites = {"novelfull.com": Site(adapter="novelfull"),
                       "freewebnovel.com": Site(adapter="freewebnovel")}
    world.run({"fantasy": 1, "sci-fi": 1}, FakeReviewer(), discover=spy)
    by_host = {}
    for host, memo in memos:
        by_host.setdefault(host, set()).add(id(memo))
    assert len(memos) >= 4 and {len(v) for v in by_host.values()} == {1}     # one memo per site...
    assert len({next(iter(v)) for v in by_host.values()}) == 2               # ...not one for all
