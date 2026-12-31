"""What a run does when books and sites fail, what it tells you, and the lncrawl call that hung."""
import logging
import subprocess
import sys
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import anthropic
import httpx
import pytest
from fastapi.testclient import TestClient

from novel_review import discovery, engine, progress, runner, site_health
from novel_review.config import Site
from novel_review.dedup import normalize_url
from novel_review.discovery import Memo
from novel_review.site_health import SiteHealth, plain
from novel_review.state import State
from novel_review.web import create_app
from tests.test_runner import FANTASY, FakeReviewer, World, cand

CERT = "transport failure (CertificateVerifyError) [retry -> direct]"


class Clock:
    def __init__(self, monkeypatch):
        self.now = 1000.0
        monkeypatch.setattr(site_health, "_monotonic", lambda: self.now)
        monkeypatch.setattr(runner, "_pause", self.pause)

    def pause(self, seconds):
        self.now += max(seconds, 60)


@pytest.fixture
def clock(monkeypatch):
    return Clock(monkeypatch)


def run(w, n, **kw):
    ctrl = runner.RunControl()
    s = w.run({"fantasy": n}, FakeReviewer(), control=ctrl, **kw)
    return s, [text for _, text in ctrl.snapshot()["events"]]


# the hang ------------------------------------------------------------------
CHILD = """
import sys, threading, time
from novel_review import engine
threading.Thread(target=sys.stdin.read, daemon=True).start()   # what serve --exit-with-parent does
time.sleep(.3)
print(engine._execute([sys.executable, "-c", "print('ran')"], timeout=20, stall=20, env=None).stdout)
"""


def test_a_program_started_while_our_stdin_is_being_read_does_not_hang():
    p = subprocess.Popen([sys.executable, "-c", CHILD], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        killer = threading.Timer(60, p.kill)
        killer.start()
        assert "ran" in p.stdout.read()
        killer.cancel()
    finally:
        p.kill()
        p.stdin.close()
        p.stdout.close()
        p.wait()


def test_a_silent_program_is_stopped_and_what_it_said_is_kept(monkeypatch, caplog):
    monkeypatch.setattr(engine, "find_lncrawl", lambda exe: sys.executable)
    code = "import sys,time; print('connecting', file=sys.stderr, flush=True); time.sleep(60)"
    with caplog.at_level(logging.INFO, "novel_review"), \
            pytest.raises(engine.EngineError, match="gave no output for 2s.*connecting"):
        engine._run_full(["-c", code], None, 30, stall=2)
    assert "started" in caplog.text and "connecting" in caplog.text


# retries -------------------------------------------------------------------
def test_a_book_whose_sample_fails_once_is_tried_again_in_the_same_run(tmp_path, clock):
    w = World(tmp_path, [cand(FANTASY[0], "Fantasy")])
    real, calls = w.sample, []

    def sample(url, **kw):
        calls.append(url)
        if len(calls) == 1:
            raise engine.EngineError("lncrawl gave no output for 180s and was stopped")
        return real(url, **kw)

    w.sample = sample
    s, events = run(w, 1)
    assert len(calls) == 2 and s.downloaded == [FANTASY[0]]
    assert any("stopped responding: nothing for 3 min" in e for e in events)
    assert any(e.startswith("Trying") and "again" in e for e in events)
    assert w.state.db.execute("SELECT COUNT(*) FROM stage_results WHERE stage='error'").fetchone()[0] == 0


def test_a_failed_download_is_tried_again_in_the_same_run(tmp_path, clock):
    w = World(tmp_path, [cand(FANTASY[0], "Fantasy")])
    real, calls = w.download, []

    def download(url, out_dir, rate_limit=None):
        calls.append(url)
        if len(calls) == 1:
            raise engine.EngineError("lncrawl failed (1): boom")
        return real(url, out_dir, rate_limit)

    w.download = download
    s, _ = run(w, 1)
    assert len(calls) == 2 and s.downloaded == [FANTASY[0]]


def test_a_site_that_fails_three_times_is_left_alone_and_its_books_are_not_spent(tmp_path, clock):
    w = World(tmp_path, [cand(t, "Fantasy") for t in FANTASY])
    calls = []

    def sample(url, **kw):
        calls.append(url)
        raise engine.EngineError("lncrawl timed out after 600s")

    w.sample = sample
    s, events = run(w, 5)
    # three failures, then one try after each of the two waits
    assert len(calls) == 5
    assert sum("trying it again in" in e for e in events) == 2
    assert any("not used any more in this run" in e for e in events)
    assert any("novelfull.com was not used" in e for e in s.errors)


def test_a_site_that_recovers_gets_all_its_books_done(tmp_path, clock):
    w = World(tmp_path, [cand(t, "Fantasy") for t in FANTASY])
    real, calls = w.sample, []

    def sample(url, **kw):
        calls.append(url)
        if len(calls) <= 3:
            raise engine.EngineError("lncrawl timed out after 600s")
        return real(url, **kw)

    w.sample = sample
    s, events = run(w, 5)
    assert sorted(s.downloaded) == sorted(FANTASY) and "novelfull.com works again" in events


def test_an_expired_certificate_gives_up_the_site_and_uses_the_others(tmp_path, clock):
    w = World(tmp_path, [])
    w.cfg.sites = {"novelcool.com": Site(adapter="novelcool"), "novelfull.com": Site(adapter="novelfull")}
    asked = []

    def discover(host, adapter, genres, pages=1, limit=None, start_page=1, skip=None, memo=None):
        asked.append(host)
        if host == "novelcool.com":
            memo.dead = plain(CERT)
            return []
        return [cand(t, "Fantasy") for t in FANTASY[:2]] if start_page == 1 else []

    s, _ = run(w, 3, discover=discover)
    assert asked.count("novelcool.com") == 1 and len(s.downloaded) == 2
    assert "novelcool.com was not used: the site's security certificate is not valid" in s.text()


def test_discovery_stops_at_the_first_certificate_error():
    class Scraper:
        n = 0

        def get_soup(self, url):
            self.n += 1
            raise RuntimeError(CERT)

    sc, memo = Scraper(), Memo()
    assert list(discovery.discover("novelcool.com", "novelcool", ["Fantasy", "Wuxia"], scraper=sc, memo=memo)) == []
    assert list(discovery.discover("novelcool.com", "novelcool", ["Xianxia"], scraper=sc, memo=memo)) == []
    assert sc.n == 1 and "certificate" in memo.dead and "'Fantasy'" in memo.failures[0]


class Lists:
    """A scraper whose list pages answer from `pages` (page number -> html or an exception)."""
    def __init__(self, pages):
        self.pages, self.asked = pages, []

    def get_soup(self, url):
        self.asked.append(url)
        page = int(url.rsplit("page=", 1)[1]) if "page=" in url else 1
        if isinstance(self.pages[page], Exception):
            raise self.pages[page]
        return self.pages[page]


def novelfull(sc, memo, page):
    return list(discovery.discover("novelfull.com", "novelfull", ["Martial"], scraper=sc, memo=memo, start_page=page))


def test_a_404_after_the_first_page_is_the_end_of_the_list():
    gone = RuntimeError("404 Client Error:  for url: https://novelfull.com/genre/Martial?page=5")
    sc, memo = Lists({1: gone, 5: gone}), Memo()
    assert novelfull(sc, memo, 5) == [] and memo.failures == [] and memo.outages == []
    assert novelfull(sc, memo, 1) == [] and len(memo.failures) == 1   # the list itself is not there: worth telling
    assert memo.outages == []                                         # but the site answers


def test_a_list_page_that_could_not_be_read_is_asked_for_again(monkeypatch):
    def parse(html, base):
        if "overloaded" in html:
            raise RuntimeError("the server is overloaded")
        return []
    monkeypatch.setitem(discovery.LAYOUTS, "novelfull",
                        replace(discovery.LAYOUTS["novelfull"], parse_listing=parse))
    sc, memo = Lists({1: "overloaded"}), Memo()
    novelfull(sc, memo, 1)
    assert memo.outages == ["the server is overloaded"] and not memo.read
    sc.pages[1] = "<html></html>"
    novelfull(sc, memo, 1)
    assert memo.read and len(sc.asked) == 2
    novelfull(sc, memo, 1)
    assert len(sc.asked) == 2   # read now, so it is kept


def test_a_site_is_not_asked_for_more_lists_after_three_failures_in_a_row():
    class Down:
        def __init__(self, works=()):
            self.works, self.asked = works, []

        def get_soup(self, url):
            self.asked.append(url)
            if len(self.asked) in self.works:
                return "<html></html>"
            raise RuntimeError("HTTP 503")

    genres = ["Fantasy", "Wuxia", "Xianxia", "Martial", "Action", "Comedy", "Drama"]
    sc, memo = Down(), Memo()
    assert list(discovery.discover("novelfull.com", "novelfull", genres, scraper=sc, memo=memo)) == []
    assert len(sc.asked) == 3 and len(memo.outages) == 3
    sc, memo = Down(works=(3,)), Memo()   # a list that can be read starts the count again
    assert list(discovery.discover("novelfull.com", "novelfull", genres, scraper=sc, memo=memo)) == []
    assert len(sc.asked) == 6 and memo.read and len(memo.outages) == 3


def test_lists_that_keep_failing_are_left_alone_for_a_while(tmp_path, clock):
    w = World(tmp_path, [])
    w.cfg.sites = {"fb2.top": Site(adapter="novelfull"), "novelfull.com": Site(adapter="novelfull")}
    asked = []

    def discover(host, adapter, genres, pages=1, limit=None, start_page=1, skip=None, memo=None):
        asked.append(host)
        if host == "fb2.top":
            memo.failures.append("the list could not be read")
            memo.outages.append("HTTP 503")
            return []
        memo.read = True
        return [cand(f"{FANTASY[0]} {start_page}", "Fantasy")] if start_page < 8 else []

    _, events = run(w, 50, discover=discover, pages=10)
    assert asked.count("novelfull.com") == 8 and asked.count("fb2.top") == 3
    assert any("fb2.top" in e and "Its lists are left alone; trying it again in 10 min" in e for e in events)
    assert not any("not used any more" in e for e in events)


def test_after_a_pause_one_failed_list_is_enough(clock):
    h, memo = SiteHealth(lists=True), Memo()
    assert h.tries_left("a") == memo.tries == 3
    while not h.wait_left("a"):
        h.failed("a", "HTTP 503")
    clock.now += 600
    assert h.tries_left("a") == 1

    class Scraper:
        def __init__(self, works):
            self.works, self.asked = works, 0

        def get_soup(self, url):
            self.asked += 1
            if self.asked in self.works:
                return "<html></html>"
            raise RuntimeError("HTTP 503")

    genres = ["Fantasy", "Wuxia", "Xianxia", "Martial", "Action", "Comedy", "Drama"]
    for works, asked in (((), 1), ((1,), 4)):   # a list that can be read gives it all its tries back
        sc, memo = Scraper(works), Memo()
        memo.tries = h.tries_left("a")
        assert list(discovery.discover("novelfull.com", "novelfull", genres, scraper=sc, memo=memo)) == []
        assert sc.asked == asked
    h.ok("a")
    assert h.tries_left("a") == 3


def test_a_replaced_book_is_not_a_failure_of_a_later_run(tmp_path):
    with State(tmp_path / "t.db") as st:
        ids = []
        for n, data in enumerate(({"attempts": 1}, {"attempts": 1, "permanent": True, "replaced": True})):
            nid = st.add_novel(url=f"https://novelfull.com/{n}.html", site="novelfull.com", title=f"Book {n}")
            st.set_state(nid, "approved")
            st.set_stage(nid, "error", "error", "HTTP 500", {"stage": "download", **data})
            ids.append(nid)
        snap = progress.snapshot(st, st.start_run({"fantasy": 2}))
        assert [b["id"] for b in snap["failed"]] == ids[:1]
        assert [b["id"] for b in snap["accepted"]] == ids[:1]


def test_lists_are_never_given_up_for_good(clock):
    h = SiteHealth(lists=True)
    for wait in (600, 1200, 1200, 1200):
        while not h.wait_left("a"):
            h.failed("a", "HTTP 503")
        assert h.wait_left("a") == wait and not h.dead
        clock.now += wait


def test_site_health_success_forgets_failures(clock):
    h = SiteHealth()
    assert [bool(h.failed("a", "x")) for _ in range(2)] == [False, False]
    h.ok("a")
    assert not h.failed("a", "x") and h.wait_left("a") == 0


# what you see ----------------------------------------------------------------
def test_dashboard_says_what_failed_and_the_log_page_shows_the_log(tmp_path):
    db = tmp_path / "t.db"
    client = TestClient(create_app(db, tmp_path / "none.yaml"))
    with State(db) as st:
        rid = st.start_run({"fantasy": 2})
        nid = st.add_novel(url="https://novelfull.com/a.html", site="novelfull.com", title="Stuck Book")
        st.set_stage(nid, "error", "hold", f"#{nid} review: lncrawl timed out after 600s",
                     {"attempts": 1, "stage": "review"})
        st.db.execute("UPDATE novels SET updated='2999-01-01T00:00:00+00:00' WHERE id=?", (nid,))
        st.db.commit()
        ctrl = runner.RunControl()
        ctrl.add_event("something <b>happened</b>")
        ctrl.set_problems({"novelcool.com": "not used any more in this run: certificate"})
        runner.register_control(rid, ctrl)
    try:
        page = client.get("/dashboard").text
    finally:
        runner.unregister_control(rid, ctrl)
    assert "Failed: 1</h3>" in page and "Review failed (1&times;)" in page and "later in this run, or in the next one" in page
    assert "did not finish in 10 min" in page and "approved earlier" not in page
    assert "something &lt;b&gt;happened" in page and "Sites with problems" in page
    assert "Failed books: 1" in page and 'sse-swap="tick"' in page

    assert "Nothing yet" in client.get("/log").text
    (tmp_path / "novel_review.log").write_text(
        "2026-12-27 10:00:00,000 INFO novel_review.runner: all good\n"
        "2026-12-27 10:00:01,000 ERROR novel_review.engine: it <hung>\nTraceback line\n", encoding="utf-8")
    text = client.get("/log").text
    assert text.index("it &lt;hung&gt;") < text.index("Traceback line") < text.index("all good")
    assert "all good" not in client.get("/log?problems=1").text


def test_failed_books_can_be_given_back_to_the_next_run(tmp_path):
    db = tmp_path / "t.db"
    client = TestClient(create_app(db, tmp_path / "none.yaml"))
    with State(db) as st:
        nid = st.add_novel(url="https://novelfull.com/a.html", site="novelfull.com", title="Gave Up")
        st.set_stage(nid, "error", "hold", "x", {"attempts": runner.MAX_ERROR_ATTEMPTS, "stage": "review"})
    assert "1 failed too often" in client.get("/dashboard").text
    assert "cleared the failures of 1 books" in client.post("/errors/clear").text
    with State(db) as st:
        assert st.get_stage(nid, "error") is None


@pytest.mark.parametrize("busy", [
    "OperationalError: (sqlite3.OperationalError) disk I/O error",
    ("PermissionError: [WinError 32] The process cannot access the file because it is being used by another process: "
    "'C:\\\\LNCrawl\\\\config.json.tmp0' -> 'C:\\\\LNCrawl\\\\config.json'")])
def test_a_busy_lncrawl_file_is_tried_again_and_frames_are_not_shown(monkeypatch, busy):
    frame = "\u2500" * 300 + "\u256e\n\u2502 x = 1 \u2502\n"
    said = [frame + busy + "\n", "", frame + "LNException: no such book\n"]
    monkeypatch.setattr(engine, "find_lncrawl", lambda exe: "lncrawl")
    monkeypatch.setattr(engine, "_execute", lambda cmd, **k: subprocess.CompletedProcess(cmd, int(bool(said[0])), "out", said.pop(0)))
    monkeypatch.setattr(engine.time, "sleep", lambda s: None)
    assert engine._run_full(["x"], None, 5)[0] == "out"
    with pytest.raises(engine.EngineError, match="no such book") as e:
        engine._run_full(["x"], None, 5)
    assert "\u2500" not in str(e.value) and not said


def test_a_book_that_failed_before_is_tried_first(tmp_path):
    books = [cand(t, "Fantasy") for t in FANTASY[:3]]
    for b, rating in zip(books, (9.5, 9.0, 8.5), strict=True):
        b.rating, b.votes = rating, 900
    w = World(tmp_path, books)
    nid = w.state.add_novel(url=normalize_url(books[2].url), source_url=books[2].url, site=books[2].site, title=books[2].title, author=books[2].author,
                            genres=["Fantasy"], rating=8.5, votes=900, chapters=200, status="completed",
                            synopsis=books[2].synopsis)
    w.state.set_stage(nid, "error", "hold", "lncrawl timed out after 600s", {"attempts": 1, "stage": "review"})
    s = w.run({"fantasy": 1}, FakeReviewer())
    assert s.downloaded == [FANTASY[2]] and not w.state.get_stage(nid, "error")


def test_the_page_says_when_a_failed_book_is_tried_again():
    from novel_review.progress import _next_try
    b = {"gave_up": False, "site": "a.com", "category": "fantasy"}
    assert _next_try(b, {"fantasy": (33, 33)}, set(), False) == "in the next run: fantasy already has its 33 books"
    assert "later in this run" in _next_try(b, {"fantasy": (3, 33)}, set(), False)
    assert _next_try(b, {}, set(), True) == "in the next run"
    assert "turned on" in _next_try(b, {}, {"a.com"}, False)
    assert "allow" in _next_try({**b, "gave_up": True}, {}, set(), False)


def test_errors_are_shown_without_frames_and_program_words():
    assert plain("lncrawl failed (1): " + "\u2500" * 200 + "\u256e") == "lncrawl failed (1):"
    assert "garbled" in plain("1 validation error for ReviewResult Invalid JSON")


# the computer sleeps, the connection drops -----------------------------------
def test_time_the_computer_slept_counts_toward_neither_limit(monkeypatch):
    monkeypatch.setattr(engine, "find_lncrawl", lambda exe: sys.executable)
    real, began = time.monotonic, time.monotonic()
    # ten hours pass at once, a second into the run
    monkeypatch.setattr(engine, "time", SimpleNamespace(
        monotonic=lambda: real() + (36_000 if real() - began > 1 else 0), sleep=time.sleep))
    out, _ = engine._run_full(["-c", "import time; time.sleep(3); print('done')"], None, 60, stall=30)
    assert "done" in out


class Unreachable(FakeReviewer):
    """The API cannot be reached for the first `failures` reviews."""

    def __init__(self, failures, error=None):
        super().__init__()
        self.failures = failures
        self.error = error or anthropic.APIConnectionError(request=None)

    def review(self, *a, **kw):
        if self.failures:
            self.failures -= 1
            raise self.error
        return super().review(*a, **kw)


def error_rows(w):
    return w.state.db.execute("SELECT COUNT(*) FROM stage_results WHERE stage='error'").fetchone()[0]


def test_a_lost_connection_is_waited_out_and_the_same_book_is_reviewed(tmp_path, monkeypatch):
    waited = []
    monkeypatch.setattr(runner, "_pause", waited.append)
    w = World(tmp_path, [cand(FANTASY[0], "Fantasy")])
    rv, ctrl = Unreachable(3), runner.RunControl()
    s = w.run({"fantasy": 1}, rv, control=ctrl)
    assert s.downloaded == [FANTASY[0]] and not s.errors and not error_rows(w)
    assert sum(waited) == 15 + 30 + 60
    assert rv.screened == [FANTASY[0]]   # what was done before the connection dropped is not redone
    assert sum("no connection" in text for _, text in ctrl.snapshot()["events"]) == 3


@pytest.mark.parametrize("status, kind", [(429, anthropic.RateLimitError), (529, anthropic.InternalServerError)])
def test_a_busy_api_is_waited_out_like_a_lost_connection(tmp_path, monkeypatch, status, kind):
    waited = []
    monkeypatch.setattr(runner, "_pause", waited.append)
    w = World(tmp_path, [cand(FANTASY[0], "Fantasy")])
    busy = kind("overloaded", response=httpx.Response(status, request=httpx.Request("POST", "https://x")), body=None)
    ctrl = runner.RunControl()
    s = w.run({"fantasy": 1}, Unreachable(2, busy), control=ctrl)
    assert s.downloaded == [FANTASY[0]] and not s.errors and not error_rows(w)   # the book is not spent
    assert sum(waited) == 15 + 30
    assert sum("busy or out of order" in text for _, text in ctrl.snapshot()["events"]) == 2


def test_a_connection_that_stays_lost_stops_the_run_and_spends_no_book(tmp_path, monkeypatch):
    waited = []
    monkeypatch.setattr(runner, "_pause", waited.append)
    w = World(tmp_path, [cand(t, "Fantasy") for t in FANTASY[:3]])
    rv = Unreachable(10_000)
    s = w.run({"fantasy": 3}, rv)
    assert sum(waited) == sum(runner._API_WAITS) and len(rv.screened) == 1
    assert any("could not be reached" in e for e in s.errors) and not error_rows(w)
    assert w.state.get_run(s.run_id)["status"] == "failed"


def test_stop_works_while_waiting_for_the_connection(tmp_path, monkeypatch):
    ctrl = runner.RunControl()
    monkeypatch.setattr(runner, "_pause", lambda seconds: ctrl.stop())
    w = World(tmp_path, [cand(FANTASY[0], "Fantasy")])
    s = w.run({"fantasy": 1}, Unreachable(10_000), control=ctrl)
    assert w.state.get_run(s.run_id)["status"] == "stopped"


class Failing:
    """A site whose first `times` requests end with `error`."""
    def __init__(self, error, times=10 ** 6):
        self.error, self.times, self.asked = error, times, []

    def get_soup(self, url):
        self.asked.append(url)
        if len(self.asked) <= self.times:
            raise self.error
        return "<html></html>"


def test_an_error_without_words_is_named(clock):
    sc, memo = Failing(TimeoutError()), Memo()
    novelfull(sc, memo, 1)
    assert memo.outages == ["TimeoutError"]


def test_a_list_read_while_out_of_memory_is_read_again_and_not_held_against_the_site():
    sc, memo, waits = Failing(MemoryError(), times=2), Memo(), []
    with engine.waiting_with(lambda s, e: waits.append(s) or True):
        novelfull(sc, memo, 1)
    assert memo.read and len(sc.asked) == 3 and waits == [15, 30]
    assert memo.outages == [] and memo.failures == []


def test_memory_that_does_not_come_back_is_no_failure_of_the_site():
    sc, memo = Failing(MemoryError()), Memo()
    with engine.waiting_with(lambda s, e: True), pytest.raises(engine.CannotStart, match="virtual memory"):
        novelfull(sc, memo, 1)
    assert memo.outages == [] and memo.failures == []


def test_a_run_stops_when_the_lists_cannot_be_read_for_lack_of_memory(tmp_path):
    w = World(tmp_path, [])
    w.cfg.sites = {"novelfull.com": Site(adapter="novelfull")}

    def discover(host, adapter, genres, **kw):
        raise engine.CannotStart("Windows is out of virtual memory")

    s, _ = run(w, 1, discover=discover)
    assert any(e.startswith("run stopped") for e in s.errors)
