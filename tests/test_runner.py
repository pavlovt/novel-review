import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from types import SimpleNamespace

import pytest

from novel_review import library, runner
from novel_review.ai_review import AIFatal, ScreenResult, Verdict
from novel_review.config import Site, load_config
from novel_review.filters import Candidate
from novel_review.heuristics import HeuristicsConfig
from novel_review.state import State
from tests.test_heuristics import good

H = HeuristicsConfig(min_chars=300, min_total_chars=600)

FANTASY = ["Dragon Throne Saga", "Silver Moon Cultivator", "Iron Mountain Sect",
           "Ember Crown Chronicle", "Jade Lotus Path"]
SCIFI = ["Orbital Salvage Crew", "Quantum Garden Logs", "Nebula Courier Run"]


def cand(title, genre, rating=9.0, host="novelfull.com", **kw):
    slug = title.lower().replace(" ", "-")
    f = {"url": f"https://{host}/{slug}.html", "title": title, "author": f"Writer of {slug}",
         "genres": [genre], "status": "completed", "chapters": 200, "rating": rating, "votes": 500,
         "synopsis": f"A story called {title}."}
    return Candidate(**{**f, **kw})


class FakeReviewer:
    def __init__(self, reject=()):
        self.reject, self.screened, self.reviewed = set(reject), [], []

    def screen(self, title, synopsis, category):
        self.screened.append(title)
        return ScreenResult(fits_category=True, reason="ok")

    def review(self, title, category, chapters, defer=False):
        self.reviewed.append(title)
        if title in self.reject:
            return Verdict("reject", 3.0, "fake", "weak prose")
        return Verdict("accept", 8.0, "fake", "good")


class World:
    def __init__(self, tmp_path, books):
        self.cfg = load_config("config.yaml")
        self.cfg.filters.max_months_since_update = 12   # not the user's setting: tests rely on it
        self.cfg.review.accept_at, self.cfg.review.reject_at = 7.0, 5.0   # likewise
        self.cfg.download.library_dir = str(tmp_path / "lib")
        self.cfg.sites = {"novelfull.com": Site(adapter="novelfull")}
        self.cfg.off_sites = {}
        self.books, self.downloads, self.discovered = books, [], []
        self.state_path = tmp_path / "s.db"
        self.state = State(self.state_path)
        self.lock = tmp_path / "run.lock"

    def discover(self, host, adapter, genres, pages=1, limit=None, start_page=1, skip=None):
        self.discovered.append((start_page, skip))
        return [c for c in self.books if set(c.genres) & set(genres)] if start_page == 1 else []

    def sample(self, url, first=3, last=1):
        return None, [SimpleNamespace(text=good(0)), SimpleNamespace(text=good(1))]

    def download(self, url, out_dir, rate_limit=None):
        self.downloads.append(url)
        out_dir.mkdir(parents=True, exist_ok=True)
        f = out_dir / "book.epub"
        f.write_bytes(b"epub")
        return f

    def run(self, quotas, reviewer, **kw):
        return runner.run(self.state, self.cfg, quotas, reviewer, discover_fn=kw.pop("discover", self.discover),
                          sample_fn=self.sample, download_fn=kw.pop("download", self.download),
                          hcfg=H, lock_path=self.lock, **kw)


@pytest.fixture
def world(tmp_path):
    books = [cand(t, "Fantasy", 9.5 - i * 0.1) for i, t in enumerate(FANTASY)]
    books += [cand(t, "Sci-fi", 9.5 - i * 0.1) for i, t in enumerate(SCIFI)]
    w = World(tmp_path, books)
    yield w
    w.state.close()


def test_quotas_inbox_and_second_run_touches_nothing(world):
    rv = FakeReviewer()
    s = world.run({"fantasy": 3, "sci-fi": 2}, rv)
    assert s.quotas == {"fantasy": (3, 3), "sci-fi": (2, 2)}
    assert rv.reviewed == FANTASY[:3] + SCIFI[:2]          # best-rated first, stopped exactly
    inbox = world.state.all_novels("inbox")
    assert len(inbox) == 5 and all(n["file_path"] for n in inbox)
    assert len(list(library.inbox_dir(world.cfg).rglob("*.epub"))) == 5
    assert not world.lock.exists()

    library.discard(world.state, world.cfg, inbox[0]["id"])  # you discard one
    world.run({"fantasy": 3, "sci-fi": 2}, rv)
    # the second run may take the unused books, never the five already handled (discarded one too)
    assert not set(rv.reviewed[5:]) & set(FANTASY[:3] + SCIFI[:2])
    assert len(set(world.downloads)) == len(world.downloads)
    assert world.state.get_novel(inbox[0]["id"])["state"] == "discarded"


def test_second_run_with_nothing_new_is_a_noop(world):
    world.books = world.books[:3] + world.books[5:6]    # exactly 3 fantasy, 1 sci-fi
    rv = FakeReviewer()
    world.run({"fantasy": 3, "sci-fi": 1}, rv)
    library.discard(world.state, world.cfg, world.state.all_novels("inbox")[0]["id"])
    reviews, dls = list(rv.reviewed), list(world.downloads)
    s = world.run({"fantasy": 3, "sci-fi": 1}, rv)
    assert rv.reviewed == reviews and world.downloads == dls
    assert s.quotas["fantasy"] == (0, 3) and "found 0 of 3" in s.text()


def test_shortfall_reports_reasons_and_missing(world):
    rv = FakeReviewer(reject=FANTASY[:4])
    s = world.run({"fantasy": 3}, rv)
    assert s.quotas["fantasy"] == (1, 3)
    assert "found 1 of 3" in s.text() and "stage5" in s.text()
    assert runner.missing(world.state, s.run_id) == {"fantasy": 2}


def test_duplicate_skipped_before_ai_and_uncertain_held(world):
    world.state.add_novel(url="old.example/dragon-throne-saga", site="old.example",
                          title="Dragon Throne Saga", author="Writer of dragon-throne-saga")
    world.state.set_state(1, "discarded")
    world.books = [cand("Dragon Throne Saga", "Fantasy", host="novelbin.com"),
                   cand("Silver Moon Cultivator", "Fantasy", 9.0)]
    world.books[0].author = "Writer of dragon-throne-saga"
    rv = FakeReviewer()
    s = world.run({"fantasy": 2}, rv)
    assert "Dragon Throne Saga" not in rv.screened and s.duplicates == 1
    assert world.downloads == ["https://novelfull.com/silver-moon-cultivator.html"]


def test_books_on_two_sites_are_split_evenly(world):
    world.cfg.sites = {"novelfull.com": Site(adapter="novelfull", preferred=1),
                       "freewebnovel.com": Site(adapter="freewebnovel", preferred=2)}

    def both_sites(host, adapter, genres, pages=1, limit=None, start_page=1, skip=None):
        if start_page != 1:
            return []
        return [cand(t, "Fantasy", 9.5 - i * 0.1, host=host) for i, t in enumerate(FANTASY[:4])]

    rv = FakeReviewer()
    world.run({"fantasy": 4}, rv, discover=both_sites)
    assert len(rv.reviewed) == 4                       # one copy per novel, never both
    assert sorted(u.split("/")[2] for u in world.downloads) == ["freewebnovel.com"] * 2 + ["novelfull.com"] * 2


def test_uncertain_is_held_without_review(world):
    world.state.add_novel(url="old.example/silver-moon", site="old.example",
                          title="Silver Moon Cultivator", author="Someone Else")
    world.state.set_state(1, "inbox")
    world.books = [cand("Silver Moon Cultivator", "Fantasy")]
    rv = FakeReviewer()
    s = world.run({"fantasy": 1}, rv)
    assert rv.screened == [] and s.held == 1 and world.downloads == []
    assert world.state.links("possible")


def test_download_error_is_recorded_and_run_continues(world):
    calls = []

    def flaky(url, out_dir, rate_limit=None):
        calls.append(url)
        if len(calls) == 1:
            raise RuntimeError("network down")
        return world.download(url, out_dir, rate_limit)

    s = world.run({"fantasy": 2}, FakeReviewer(), download=flaky)
    assert s.quotas["fantasy"] == (2, 2) and any("network down" in e for e in s.errors)
    first = world.state.find_by_url("novelfull.com/dragon-throne-saga.html")
    assert first["state"] == "approved" and not first["file_path"]


def test_approved_without_file_is_downloaded_without_review(world):
    world.books = world.books[:1]
    nid = world.state.add_novel(url="novelfull.com/dragon-throne-saga.html", site="novelfull.com",
                                title="Dragon Throne Saga", author="Writer of dragon-throne-saga",
                                genres=["Fantasy"], chapters=200)
    world.state.set_state(nid, "approved")
    rv = FakeReviewer()
    s = world.run({"fantasy": 1}, rv)
    assert rv.screened == [] and s.quotas["fantasy"] == (1, 1)
    assert world.state.get_novel(nid)["state"] == "inbox"


def dead_pid():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def mark(world, pid, run_id=""):
    """The marker of a run that goes beside this one."""
    path = world.lock.with_name(f"{world.lock.stem}.run-{pid}-x.lock")
    path.write_text(f"{pid} {run_id}")
    return path


def test_a_run_goes_beside_another_one(world):
    other = world.state.start_run({"fantasy": 1})
    theirs = mark(world, os.getpid(), other)
    world.lock.write_text(str(os.getpid()))       # and a download outside a run
    s = world.run({"fantasy": 1}, FakeReviewer())
    assert s.quotas["fantasy"] == (1, 1)
    assert theirs.exists() and world.lock.exists()
    assert world.state.get_run(other)["status"] == "running"
    assert list(world.lock.parent.glob("*.run-*.lock")) == [theirs]   # ours is gone
    assert not world.state.db.execute("SELECT * FROM claims").fetchall()


def test_a_run_that_is_going_is_not_continued_twice(world):
    old = world.state.start_run({"fantasy": 1})
    mark(world, os.getpid(), old)
    with pytest.raises(runner.RunLocked, match="going already"):
        world.run({}, FakeReviewer(), resume_id=old)


def test_a_download_outside_a_run_waits_for_the_runs(world):
    mark(world, os.getpid(), 1)
    with pytest.raises(runner.RunLocked):
        runner._acquire(world.lock)
    assert not world.lock.exists()


def test_the_marker_of_a_dead_process_does_not_count(world):
    stale = mark(world, dead_pid(), 1)
    runner._acquire(world.lock)
    assert not stale.exists() and world.lock.exists()


def test_a_book_another_run_works_on_is_left_to_it(world):
    first = world.books[0]
    nid = world.state.add_novel(url=first.url, site=first.site, title=first.title, genres=first.genres)
    assert world.state.claim(nid, "another run", os.getpid(), lambda pid: True)
    reviewer = FakeReviewer()
    s = world.run({"fantasy": 1}, reviewer)
    assert s.quotas["fantasy"] == (1, 1) and first.title not in s.downloaded
    assert world.state.get_novel(nid)["state"] == "candidate"


def test_the_claim_of_a_dead_process_is_taken_over(world):
    nid = world.state.add_novel(url="novelfull.com/c.html", site="novelfull.com", title="C")
    assert world.state.claim(nid, "old", dead_pid(), runner._pid_alive)
    assert world.state.claim(nid, "new", os.getpid(), runner._pid_alive)
    assert not world.state.claim(nid, "third", os.getpid(), runner._pid_alive)
    world.state.unclaim("new")
    assert world.state.claim(nid, "third", os.getpid(), runner._pid_alive)


def test_interrupted_run_is_left_paused_by_the_next_run(world):
    old = world.state.start_run({"fantasy": 1})        # a run that died without finishing
    s = world.run({"fantasy": 1}, FakeReviewer())
    assert world.state.get_run(old)["status"] == "paused"
    assert "interrupted" in world.state.get_run(old)["summary"]
    assert world.state.get_run(s.run_id)["status"] == "finished"


def test_crash_inside_a_run_marks_it_failed(world, monkeypatch):
    nid = world.state.add_novel(url="novelfull.com/x.html", site="novelfull.com", title="X",
                                genres=["Fantasy"])
    world.state.set_state(nid, "approved")

    def boom(*a):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(runner, "matching_categories", boom)
    with pytest.raises(RuntimeError):
        world.run({"fantasy": 1}, FakeReviewer())
    run = world.state.get_run(1)
    assert run["status"] == "failed" and "disk gone" in run["summary"] and run["finished"]
    assert not world.lock.exists()


def test_bad_api_key_stops_the_run_at_the_first_novel(world):
    class NoKey(FakeReviewer):
        def screen(self, title, synopsis, category):
            self.screened.append(title)
            raise AIFatal("the API key was rejected")

    rv = NoKey()
    s = world.run({"fantasy": 3, "sci-fi": 2}, rv)
    assert rv.screened == FANTASY[:1]                       # not tried on every candidate
    assert any("API key was rejected" in e for e in s.errors)
    run = world.state.get_run(s.run_id)
    assert run["status"] == "failed" and "API key was rejected" in run["summary"]
    first = world.state.find_by_url("novelfull.com/dragon-throne-saga.html")
    assert first["state"] == "candidate" and world.state.get_stage(first["id"], "error") is None
    assert not world.lock.exists()


def test_run_rejects_stale_ongoing_and_mtl_novels_from_discovery(world):
    old = datetime(2020, 1, 1)
    world.books = [cand("Dragon Throne Saga", "Fantasy", 9.5, status="ongoing", last_update=old),
                   cand("Silver Moon Cultivator", "Fantasy", 9.4, has_mtl=True),
                   cand("Iron Mountain Sect", "Fantasy", 9.3)]
    rv = FakeReviewer()
    s = world.run({"fantasy": 3}, rv)
    assert rv.reviewed == ["Iron Mountain Sect"] and s.quotas["fantasy"] == (1, 3)
    why = {n["title"]: n["reason"] for n in world.state.all_novels("rejected")}
    assert "not updated" in why["Dragon Throne Saga"] and "machine-translated" in why["Silver Moon Cultivator"]


def test_download_uses_the_original_url(world):
    world.books = [cand("Dragon Throne Saga", "Fantasy")]
    world.books[0].url = "http://www.novelfull.com/dragon-throne-saga.html"
    world.run({"fantasy": 1}, FakeReviewer())
    assert world.downloads == ["http://www.novelfull.com/dragon-throne-saga.html"]


def test_run_keeps_paging_until_the_quota_is_filled(world):
    by = {1: world.books[:2], 2: world.books[2:5]}

    def by_page(host, adapter, genres, pages=1, limit=None, start_page=1, skip=None):
        world.discovered.append(start_page)
        return by.get(start_page, []) if "Fantasy" in genres else []

    rv = FakeReviewer(reject=FANTASY[:2])                 # page 1 is all rejected
    s = world.run({"fantasy": 2}, rv, discover=by_page)
    assert s.quotas["fantasy"] == (2, 2) and world.discovered == [1, 2]
    assert rv.reviewed == FANTASY[:4]


def test_run_stops_paging_when_a_listing_is_exhausted(world):
    world.books = []
    world.run({"fantasy": 2}, FakeReviewer())
    assert [p for p, _ in world.discovered] == [1]


def test_run_skips_decided_novels_before_their_page_is_fetched(world):
    world.run({"fantasy": 1}, FakeReviewer(reject=FANTASY[:1]))
    skip = world.discovered[0][1]
    assert skip("https://novelfull.com/dragon-throne-saga.html") is True   # rejected earlier
    assert skip("https://novelfull.com/never-seen.html") is False


def test_run_reviews_queued_candidates_without_discovering_them(world):
    world.books = []
    world.state.add_novel(url="novelfull.com/queued-tale.html", site="novelfull.com",
                          title="Queued Tale", author="Q", genres=["Fantasy"], chapters=100,
                          source_url="http://www.novelfull.com/queued-tale.html")
    rv = FakeReviewer()
    s = world.run({"fantasy": 1}, rv)
    assert rv.reviewed == ["Queued Tale"] and s.quotas["fantasy"] == (1, 1)
    assert world.downloads == ["http://www.novelfull.com/queued-tale.html"]   # the original url survives
    assert world.state.find_by_url("novelfull.com/queued-tale.html")["source_url"].startswith("http://www.")


# parallel downloads: different sites at the same time, one site strictly one after another -------

TWO_SITES = {"novelfull.com": Site(adapter="novelfull"), "freewebnovel.com": Site(adapter="freewebnovel")}


def test_downloads_from_different_sites_run_at_the_same_time(world):
    world.cfg.sites = dict(TWO_SITES)
    world.books = [cand("Dragon Throne Saga", "Fantasy", 9.5, host="novelfull.com"),
                   cand("Silver Moon Cultivator", "Fantasy", 9.4, host="freewebnovel.com")]
    both_running = threading.Barrier(2, timeout=10)

    def download(url, out_dir, rate_limit=None):
        both_running.wait()          # returns only if the other site's download is running too
        return world.download(url, out_dir, rate_limit)

    s = world.run({"fantasy": 2}, FakeReviewer(), download=download)
    assert s.quotas["fantasy"] == (2, 2) and not s.errors
    assert len(world.state.all_novels("inbox")) == 2


def test_one_site_never_has_two_downloads_at_once(world):
    lock, now, peak = threading.Lock(), [0], [0]

    def download(url, out_dir, rate_limit=None):
        with lock:
            now[0] += 1
            peak[0] = max(peak[0], now[0])
        time.sleep(0.05)
        with lock:
            now[0] -= 1
        return world.download(url, out_dir, rate_limit)

    s = world.run({"fantasy": 3}, FakeReviewer(), download=download)
    assert s.quotas["fantasy"] == (3, 3) and peak[0] == 1


def test_a_failed_download_is_recorded_and_the_others_still_arrive(world):
    def download(url, out_dir, rate_limit=None):
        if "dragon-throne-saga" in url:
            raise RuntimeError("no output file reported by lncrawl")
        return world.download(url, out_dir, rate_limit)

    s = world.run({"fantasy": 3}, FakeReviewer(), download=download)
    titles = {n["title"] for n in world.state.all_novels("inbox")}
    # the failure frees its place in the quota, so the run goes on and takes the next candidate
    assert "Dragon Throne Saga" not in titles and len(titles) == 3 and s.quotas["fantasy"] == (3, 3)
    bad = world.state.find_by_url("novelfull.com/dragon-throne-saga.html")
    assert bad["state"] == "approved" and not bad["file_path"]          # retried by the next run
    assert any("no output file" in e for e in s.errors)


def test_a_truncated_book_never_reaches_the_inbox(world, tmp_path):
    import zipfile

    def download(url, out_dir, rate_limit=None):      # a source that stops after 10 of the 200 chapters
        out_dir.mkdir(parents=True, exist_ok=True)
        f = out_dir / "Short.epub"
        with zipfile.ZipFile(f, "w") as z:
            for i in range(10):
                z.writestr(f"EPUB/chapter_{i:05d}.xhtml", "<html/>")
        return f

    s = world.run({"fantasy": 1}, FakeReviewer(), download=download)
    assert not world.state.all_novels("inbox") and s.quotas["fantasy"][0] == 0
    assert any("truncated download" in e for e in s.errors)
    assert not list((library.inbox_dir(world.cfg)).glob("*.epub"))
    assert not any(p.name.startswith(".tmp-") for p in library.inbox_dir(world.cfg).iterdir())


def test_each_book_is_filed_as_soon_as_it_arrives_not_when_the_slowest_ends(world):
    world.cfg.sites = dict(TWO_SITES)
    world.books = [cand("Dragon Throne Saga", "Fantasy", 9.5, host="novelfull.com"),
                   cand("Silver Moon Cultivator", "Fantasy", 9.4, host="freewebnovel.com")]
    inbox = library.inbox_dir(world.cfg)
    seen = []

    def download(url, out_dir, rate_limit=None):
        if "freewebnovel" in url:                       # the slow one: waits until the quick one is filed
            for _ in range(100):
                if list(inbox.rglob("*.epub")):
                    seen.append(True)
                    break
                time.sleep(0.05)
        return world.download(url, out_dir, rate_limit)

    world.run({"fantasy": 2}, FakeReviewer(), download=download)
    assert seen == [True] and len(world.state.all_novels("inbox")) == 2


def test_a_copy_of_a_book_that_is_still_downloading_is_not_downloaded_again(world):
    world.cfg.sites = dict(TWO_SITES)
    world.books = [cand("Dragon Throne Saga", "Fantasy", 9.5, host="novelfull.com", author="Same Writer"),
                   cand("Dragon Throne Saga", "Fantasy", 9.4, host="freewebnovel.com", author="Same Writer")]
    release = threading.Event()

    def download(url, out_dir, rate_limit=None):
        release.wait(5)              # the first copy is still downloading while the second is looked at
        return world.download(url, out_dir, rate_limit)

    class Releasing(FakeReviewer):
        def review(self, *a, **kw):
            out = super().review(*a, **kw)
            release.set()            # let the download finish only once a review has happened
            return out

    world.run({"fantasy": 2}, Releasing(), download=download)
    assert len(world.state.all_novels("inbox")) == 1 and len(world.downloads) == 1

@pytest.mark.parametrize("cap, slow_books", [(300, 1), (0, 3)])
def test_a_busy_site_does_not_fill_the_whole_quota(world, cap, slow_books):
    world.cfg.sites = dict(TWO_SITES)
    world.cfg.download.max_queued_chapters_per_site = cap        # 0 = no limit
    slow = ["Crimson Tide Alchemist", "Hollow Crown Chronicle", "Ashen Lantern Walker"]
    quick = ["Silver Moon Cultivator", "Iron Garden Wizard", "Paper Lion Kingdom"]
    world.books = ([cand(t, "Fantasy", 9.9 - n / 10, host="freewebnovel.com") for n, t in enumerate(slow)]
                   + [cand(t, "Fantasy", 9.0 - n / 10, host="novelfull.com") for n, t in enumerate(quick)])
    inbox = library.inbox_dir(world.cfg)

    def download(url, out_dir, rate_limit=None):
        if "freewebnovel" in url:                 # the slow site: not done before two quick books are filed
            for _ in range(40):
                if len(list(inbox.glob("*.epub"))) >= 2:
                    break
                time.sleep(0.05)
        return world.download(url, out_dir, rate_limit)

    rv = FakeReviewer()
    s = world.run({"fantasy": 3}, rv, download=download)
    assert s.quotas["fantasy"] == (3, 3) and not s.errors
    # 200 chapters wait on the slow site: a second book would pass 300, so the quick site is used
    assert len([t for t in rv.reviewed if t in slow]) == slow_books


def test_books_held_back_for_a_busy_site_are_taken_when_the_queue_has_room(world):
    world.cfg.download.max_queued_chapters_per_site = 300
    done_at = []

    def download(url, out_dir, rate_limit=None):
        time.sleep(0.15)                          # long enough for the next book to be held back
        done_at.append(url)
        return world.download(url, out_dir, rate_limit)

    rv = FakeReviewer()
    s = world.run({"fantasy": 3}, rv, download=download)
    assert s.quotas["fantasy"] == (3, 3) and not s.errors and len(rv.reviewed) == 3
    assert len(world.state.all_novels("inbox")) == 3 and len(done_at) == 3


def test_the_queue_limit_is_in_the_config_and_checked():
    assert load_config("config.yaml").download.max_queued_chapters_per_site == 3000


def test_a_finished_download_is_filed_while_the_run_is_still_listing(world):
    world.books = [cand("Dragon Throne Saga", "Fantasy", 9.5)]
    finished, inbox_count = threading.Event(), []

    def download(url, out_dir, rate_limit=None):
        path = world.download(url, out_dir, rate_limit)
        finished.set()
        return path

    def discover(host, adapter, genres, pages=1, limit=None, start_page=1, skip=None):
        if start_page == 1:
            return world.discover(host, adapter, genres, pages, limit, start_page, skip)
        assert finished.wait(5)                  # a long listing: the download is done meanwhile
        time.sleep(0.3)
        skip("https://novelfull.com/some-other-book.html")      # discovery asks this between fetches
        inbox_count.append(len(list(library.inbox_dir(world.cfg).rglob("*.epub"))))
        return []

    world.run({"fantasy": 2}, FakeReviewer(), download=download, discover=discover)
    assert inbox_count == [1]                    # filed during the listing, not after it


def test_approved_books_held_back_for_a_busy_site_count_toward_the_quota(world):
    """A download-only run (quota = the approved books) must not review new candidates because the
    approved ones are queued behind a busy site."""
    world.cfg.sites = dict(TWO_SITES)
    world.cfg.download.max_queued_chapters_per_site = 400
    world.books = [cand("Silver Moon Cultivator", "Fantasy", 9.9, host="freewebnovel.com")]   # a free site
    for i, name in enumerate(("Crimson Lantern Chronicle", "Whispering Tide Oath", "Ashen Crown Rebirth")):
        nid = world.state.add_novel(**{k: v for k, v in cand(name, "Fantasy", 9.0,
                                                              chapters=300).__dict__.items()
                                       if k in ("url", "site", "title", "author", "genres", "status", "chapters",
                                                "rating", "votes", "synopsis")})
        world.state.add_score(nid, "fake", {"prose": 8}, 8.0, "good")
        world.state.set_state(nid, "approved", "AI 8.0")

    def download(url, out_dir, rate_limit=None):
        time.sleep(0.4)
        return world.download(url, out_dir, rate_limit)

    rv = FakeReviewer()
    s = world.run({"fantasy": 3}, rv, download=download)
    assert rv.screened == [] and rv.reviewed == []             # nothing new was looked at
    assert s.quotas["fantasy"] == (3, 3) and not s.errors
    assert len(world.state.all_novels("inbox")) == 3


def test_two_runs_at_once_share_no_book_and_take_turns_on_a_site(world):
    """The real runner, twice at the same time, over the same list of books."""
    busy, most, downloaded = [], [], []

    def slow(url, out_dir, rate_limit=None):
        busy.append(url)
        most.append(len(busy))
        time.sleep(0.05)
        busy.remove(url)
        downloaded.append(url)
        return world.download(url, out_dir, rate_limit)

    summaries, errors = [], []

    def go():
        state = State(world.state_path)
        try:
            summaries.append(runner.run(state, world.cfg, {"fantasy": 2}, FakeReviewer(), discover_fn=world.discover,
                                        sample_fn=world.sample, download_fn=slow, hcfg=H, lock_path=world.lock))
        except Exception as e:  # noqa: BLE001 - shown by the assert below
            errors.append(e)
        finally:
            state.close()

    threads = [threading.Thread(target=go) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not errors and len(summaries) == 2
    assert [s.quotas["fantasy"] for s in summaries] == [(2, 2), (2, 2)]
    assert len(downloaded) == len(set(downloaded)) == 4
    assert max(most) == 1
    assert not list(world.lock.parent.glob("*.run-*.lock"))
    assert not world.state.db.execute("SELECT * FROM claims").fetchall()


def test_a_step_of_a_run_can_be_called_by_itself(world):
    st = world.state
    rid = st.start_run({"fantasy": 2}, st.add_batch("en", "One", "One"))
    ctrl = runner.RunControl()
    ctrl.owner = "test"
    r = runner.Run(st, world.cfg, {"fantasy": 2}, FakeReviewer(), world.discover, world.sample, world.download,
                   H, 1, 30, None, lambda *a, **k: [], st.get_run(rid)["batch_id"], rid, ctrl)
    assert r.todo == ["fantasy"] and r.quota("fantasy") == (0, 2) and r.needs("fantasy")
    nid = st.add_novel(url="https://novelfull.com/x", site="novelfull.com", title="X")
    r.touched(nid)
    assert st.get_novel(nid)["seen_run"] == rid and ctrl.snapshot()["touched_books"] == [nid]
    st.add_to_quota(rid, "fantasy", 2)
    assert not r.needs("fantasy")

