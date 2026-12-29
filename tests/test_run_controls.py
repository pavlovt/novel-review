"""Tests for run pause/resume/stop controls, live tracking, and the redesigned dashboard."""
from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

from novel_review import progress, runner
from novel_review.ai_review import AIFatal, ScreenResult, Verdict
from novel_review.config import Site, load_config
from novel_review.dedup import normalize_url
from novel_review.filters import Candidate
from novel_review.heuristics import HeuristicsConfig
from novel_review.state import State
from novel_review.web.app import create_app
from tests.test_heuristics import good

H_FORM = {"content-type": "application/x-www-form-urlencoded"}
HEUR = HeuristicsConfig(min_chars=300, min_total_chars=600)


def _cand(title: str, genre: str = "Fantasy", rating: float = 9.0) -> Candidate:
    slug = title.lower().replace(" ", "-")
    return Candidate(
        url=f"https://novelfull.com/{slug}.html",
        title=title,
        author=f"Author {slug}",
        genres=[genre],
        status="completed",
        chapters=200,
        rating=rating,
        votes=500,
        synopsis=f"Synopsis of {title}.",
    )


def _make_cfg(tmp_path):
    cfg = load_config("config.yaml")
    cfg.filters.max_months_since_update = 12
    cfg.review.accept_at, cfg.review.reject_at = 7.0, 5.0
    cfg.download.library_dir = str(tmp_path / "lib")
    cfg.sites = {"novelfull.com": Site(adapter="novelfull")}
    return cfg


def _wait_until(pred, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _make_web_app(tmp_path):
    db = tmp_path / "t.db"
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        yaml.safe_dump({
            "categories": {"fantasy": {"genres": ["fantasy"]}},
            "sites": {"novelfull.com": {"adapter": "novelfull"}},
            "download": {"library_dir": str(tmp_path / "lib")},
        }),
        encoding="utf-8",
    )
    app = create_app(db, cfg_path)
    return db, cfg_path, TestClient(app)


def test_run_pause_and_resume(tmp_path):
    db = tmp_path / "s.db"
    cfg = _make_cfg(tmp_path)
    lock = tmp_path / "run.lock"
    books = [
        _cand("Dragon Throne Saga", rating=9.5),
        _cand("Silver Moon Cultivator", rating=9.4),
        _cand("Iron Mountain Sect", rating=9.3),
    ]
    ctrl = runner.RunControl(language="en", sites=["novelfull.com"])

    first_reviewed = threading.Event()
    reviewed: list[str] = []

    class Reviewer:
        def screen(self, title, synopsis, category):
            return ScreenResult(fits_category=True, reason="fits")

        def review(self, title, category, chapters, defer=False):
            reviewed.append(title)
            if len(reviewed) == 1:
                ctrl.pause()
                first_reviewed.set()
            return Verdict("accept", 8.0, "fake", "great prose")

    def discover(host, adapter, genres, pages=1, limit=None, start_page=1, skip=None):
        return books if start_page == 1 else []

    def sample(url, first=3, last=1):
        return None, [SimpleNamespace(text=good(0)), SimpleNamespace(text=good(1))]

    def download(url, out_dir, rate_limit=None):
        out_dir.mkdir(parents=True, exist_ok=True)
        f = out_dir / "book.epub"
        f.write_bytes(b"epub")
        return f

    result = {}

    def work():
        with State(db) as st:
            result["summary"] = runner.run(
                st, cfg, {"fantasy": 3}, Reviewer(),
                discover_fn=discover, sample_fn=sample, download_fn=download,
                hcfg=HEUR, lock_path=lock, control=ctrl,
            )

    t = threading.Thread(target=work, daemon=True)
    t.start()
    assert first_reviewed.wait(timeout=5.0)
    assert _wait_until(lambda: ctrl.run_id is not None and State(db).get_run(ctrl.run_id)["status"] == "paused")

    # While paused, no additional book should be reviewed.
    time.sleep(0.2)
    assert len(reviewed) == 1
    assert ctrl.snapshot()["activity"] == "Paused"

    # Resume and verify the run completes normally.
    assert ctrl.resume()
    t.join(timeout=5.0)
    assert not t.is_alive()
    assert result["summary"].quotas == {"fantasy": (3, 3)}
    with State(db) as st:
        r = st.get_run(ctrl.run_id)
        assert r["status"] == "finished"
    assert not lock.exists()


def test_run_stop_while_running_and_queued_download_not_error(tmp_path):
    db = tmp_path / "s.db"
    cfg = _make_cfg(tmp_path)
    lock = tmp_path / "run.lock"
    books = [_cand("Dragon Throne Saga", rating=9.5), _cand("Orbital Salvage Crew", rating=9.4)]
    ctrl = runner.RunControl(language="en")

    dl_started = threading.Event()
    dl_release = threading.Event()

    class Reviewer:
        def screen(self, title, synopsis, category):
            return ScreenResult(fits_category=True, reason="fits")

        def review(self, title, category, chapters, defer=False):
            return Verdict("accept", 8.0, "fake", "solid")

    def discover(host, adapter, genres, pages=1, limit=None, start_page=1, skip=None):
        return books if start_page == 1 else []

    def sample(url, first=3, last=1):
        return None, [SimpleNamespace(text=good(0)), SimpleNamespace(text=good(1))]

    def download(url, out_dir, rate_limit=None):
        dl_started.set()
        dl_release.wait(timeout=5.0)
        out_dir.mkdir(parents=True, exist_ok=True)
        f = out_dir / "book.epub"
        f.write_bytes(b"epub")
        return f

    result = {}

    def work():
        with State(db) as st:
            result["summary"] = runner.run(
                st, cfg, {"fantasy": 2}, Reviewer(),
                discover_fn=discover, sample_fn=sample, download_fn=download,
                hcfg=HEUR, lock_path=lock, control=ctrl,
            )

    t = threading.Thread(target=work, daemon=True)
    t.start()
    assert dl_started.wait(timeout=5.0)
    # Wait until the second book is also queued on the same site executor.
    assert _wait_until(lambda: len(ctrl.snapshot()["queued_downloads"]) == 1)
    assert len(ctrl.snapshot()["active_downloads"]) == 1

    assert ctrl.stop()
    dl_release.set()
    t.join(timeout=5.0)
    assert not t.is_alive()
    assert not lock.exists()
    with State(db) as st:
        r = st.get_run(ctrl.run_id)
        assert r["status"] == "stopped"
        assert "stopped by user" in r["summary"]
        second = st.find_by_url(normalize_url("https://novelfull.com/orbital-salvage-crew.html"))
        assert second is not None
        assert st.get_stage(second["id"], "error") is None


def test_run_stop_while_paused(tmp_path):
    db = tmp_path / "s.db"
    cfg = _make_cfg(tmp_path)
    lock = tmp_path / "run.lock"
    books = [_cand("Dragon Throne Saga"), _cand("Orbital Salvage Crew")]
    ctrl = runner.RunControl(language="en")
    entered = threading.Event()

    class Reviewer:
        def screen(self, title, synopsis, category):
            return ScreenResult(fits_category=True, reason="fits")

        def review(self, title, category, chapters, defer=False):
            ctrl.pause()
            entered.set()
            return Verdict("reject", 3.0, "fake", "weak")

    def discover(host, adapter, genres, pages=1, limit=None, start_page=1, skip=None):
        return books if start_page == 1 else []

    def sample(url, first=3, last=1):
        return None, [SimpleNamespace(text=good(0)), SimpleNamespace(text=good(1))]

    def work():
        with State(db) as st:
            runner.run(
                st, cfg, {"fantasy": 2}, Reviewer(),
                discover_fn=discover, sample_fn=sample,
                hcfg=HEUR, lock_path=lock, control=ctrl,
            )

    t = threading.Thread(target=work, daemon=True)
    t.start()
    assert entered.wait(timeout=5.0)
    assert _wait_until(lambda: ctrl.run_id is not None and State(db).get_run(ctrl.run_id)["status"] == "paused")

    assert ctrl.stop()
    t.join(timeout=5.0)
    assert not t.is_alive()
    assert not lock.exists()
    with State(db) as st:
        r = st.get_run(ctrl.run_id)
        assert r["status"] == "stopped"
        assert "stopped by user" in r["summary"]


class _FatalRun:
    """A run on a thread: the first book's download blocks until `release`, the second book's
    review raises AIFatal, so the run ends up waiting for that download."""

    def __init__(self, tmp_path):
        self.db = tmp_path / "s.db"
        self.lock = tmp_path / "run.lock"
        self.lib = tmp_path / "lib"
        self.ctrl = runner.RunControl(language="en")
        self.dl_started = threading.Event()
        self.release = threading.Event()
        self.result: dict = {}
        self._cfg = _make_cfg(tmp_path)
        self._thread = threading.Thread(target=self._work, daemon=True)

    def _work(self):
        books = [_cand("Dragon Throne Saga", rating=9.5), _cand("Orbital Salvage Crew", rating=9.4)]
        run = self

        class Reviewer:
            def screen(self, title, synopsis, category):
                return ScreenResult(fits_category=True, reason="fits")

            def review(self, title, category, chapters, defer=False):
                if title == "Dragon Throne Saga":
                    return Verdict("accept", 8.0, "fake", "solid")
                assert run.dl_started.wait(timeout=5.0)
                raise AIFatal("the API key was rejected")

        def discover(host, adapter, genres, pages=1, limit=None, start_page=1, skip=None):
            return books if start_page == 1 else []

        def sample(url, first=3, last=1):
            return None, [SimpleNamespace(text=good(0)), SimpleNamespace(text=good(1))]

        def download(url, out_dir, rate_limit=None):
            out_dir.mkdir(parents=True, exist_ok=True)
            f = out_dir / "book.epub"
            f.write_bytes(b"epub")
            self.dl_started.set()
            self.release.wait(timeout=10.0)
            return f

        try:
            with State(self.db) as st:
                self.result["summary"] = runner.run(
                    st, self._cfg, {"fantasy": 2}, Reviewer(),
                    discover_fn=discover, sample_fn=sample, download_fn=download,
                    hcfg=HEUR, lock_path=self.lock, control=self.ctrl,
                )
        except BaseException as e:  # noqa: BLE001 - the test looks at it
            self.result["raised"] = e

    def start_and_wait_for_wind_down(self):
        self._thread.start()
        assert _wait_until(lambda: self.ctrl.snapshot()["activity"].startswith(
            "Waiting for remaining downloads"))

    def join(self):
        self._thread.join(timeout=5.0)
        assert not self._thread.is_alive()

    def row(self):
        with State(self.db) as st:
            return st.get_run(self.ctrl.run_id)

    def tmp_dirs(self):
        return list(self.lib.rglob(".tmp-*"))


@pytest.mark.parametrize("pause_first", [False, True])
def test_run_stop_while_winding_down_after_fatal_ai_error(tmp_path, pause_first):
    run = _FatalRun(tmp_path)
    try:
        run.start_and_wait_for_wind_down()
        assert run.tmp_dirs()   # the download is under way
        if pause_first:
            assert run.ctrl.pause()
            assert _wait_until(lambda: run.row()["status"] == "paused")
        assert run.ctrl.stop()
        run.join()   # the download is still blocked: a stop does not wait for it
    finally:
        run.release.set()

    assert "raised" not in run.result
    r = run.row()
    assert r["status"] == "stopped" and r["finished"]
    assert "the API key was rejected" in r["summary"]
    assert r["summary"].endswith("stopped by user")
    assert run.result["summary"].downloaded == []
    assert runner.get_control(run.ctrl.run_id) is None
    assert not run.lock.exists()
    assert _wait_until(lambda: not run.tmp_dirs())   # the worker removes what it still had open


def test_run_pause_and_resume_while_winding_down_after_fatal_ai_error(tmp_path):
    run = _FatalRun(tmp_path)
    try:
        run.start_and_wait_for_wind_down()
        assert run.ctrl.pause()
        assert _wait_until(lambda: run.row()["status"] == "paused")
        assert run.ctrl.resume()
        assert _wait_until(lambda: run.row()["status"] == "running")
    finally:
        run.release.set()
    run.join()

    assert "raised" not in run.result
    assert run.result["summary"].downloaded == ["Dragon Throne Saga"]
    r = run.row()
    assert r["status"] == "failed" and r["finished"]
    assert "the API key was rejected" in r["summary"] and "stopped by user" not in r["summary"]
    assert not run.lock.exists() and not run.tmp_dirs()


def test_run_control_tracks_live_stage_and_downloads(tmp_path):
    db = tmp_path / "s.db"
    cfg = _make_cfg(tmp_path)
    lock = tmp_path / "run.lock"
    books = [_cand("Tracked Book")]
    ctrl = runner.RunControl(language="en", sites=["novelfull.com"])
    stages_seen: list[str] = []

    class Reviewer:
        def screen(self, title, synopsis, category):
            stages_seen.append(ctrl.snapshot()["current_book_stage"])
            return ScreenResult(fits_category=True, reason="fits")

        def review(self, title, category, chapters, defer=False):
            stages_seen.append(ctrl.snapshot()["current_book_stage"])
            return Verdict("accept", 8.5, "fake-model", "compelling opening")

    def discover(host, adapter, genres, pages=1, limit=None, start_page=1, skip=None):
        return books if start_page == 1 else []

    def sample(url, first=3, last=1):
        stages_seen.append(ctrl.snapshot()["current_book_stage"])
        return None, [SimpleNamespace(text=good(0)), SimpleNamespace(text=good(1))]

    dl_snap = {}

    def download(url, out_dir, rate_limit=None):
        dl_snap.update(ctrl.snapshot())
        out_dir.mkdir(parents=True, exist_ok=True)
        f = out_dir / "book.epub"
        f.write_bytes(b"epub")
        return f

    with State(db) as st:
        sm = runner.run(
            st, cfg, {"fantasy": 1}, Reviewer(),
            discover_fn=discover, sample_fn=sample, download_fn=download,
            hcfg=HEUR, lock_path=lock, control=ctrl,
        )
        assert stages_seen == ["AI synopsis screen", "Fetching sample chapters", "AI review"]
        nid = st.find_by_url(normalize_url("https://novelfull.com/tracked-book.html"))["id"]
        assert nid in dl_snap["active_downloads"]
        snap = progress.snapshot(st, sm.run_id)
        [a] = snap["accepted"]
        assert a["download_status"] == "downloaded"
        assert a["download_label"] == "Downloaded (in inbox)"
        assert a["review_text"] == "compelling opening"


def test_web_pause_resume_stop_routes_and_csrf(tmp_path):
    db, _cfg_path, client = _make_web_app(tmp_path)
    with State(db) as st:
        active_id = st.start_run({"fantasy": 3})
        done_id = st.start_run({"fantasy": 1})
        st.add_to_quota(done_id, "fantasy")
        st.finish_run(done_id, "finished")

    ctrl = runner.RunControl(language="en")
    runner.register_control(active_id, ctrl)
    try:
        # Cross-site POST refused
        assert client.post(
            f"/run/{active_id}/pause",
            headers={**H_FORM, "sec-fetch-site": "cross-site"},
        ).status_code == 403

        # Cannot pause/resume/stop a finished run
        r = client.post(f"/run/{done_id}/pause", headers=H_FORM, follow_redirects=True)
        assert "not active" in r.text
        r = client.post(f"/run/{done_id}/resume", headers=H_FORM, follow_redirects=True)
        assert "already has all its books" in r.text
        r = client.post(f"/run/{done_id}/stop", headers=H_FORM, follow_redirects=True)
        assert "not active" in r.text

        # Pause -> Resume -> Stop on active run
        r = client.post(f"/run/{active_id}/pause", headers=H_FORM, follow_redirects=True)
        assert "pause requested" in r.text
        assert ctrl.is_paused()
        with State(db) as st:
            assert st.get_run(active_id)["status"] == "paused"

        r = client.post(f"/run/{active_id}/resume", headers=H_FORM, follow_redirects=True)
        assert "resumed run" in r.text
        assert not ctrl.is_paused()
        with State(db) as st:
            assert st.get_run(active_id)["status"] == "running"

        r = client.post(f"/run/{active_id}/stop", headers=H_FORM, follow_redirects=True)
        assert "stop requested" in r.text
        assert ctrl.is_stopped()
    finally:
        runner.unregister_control(active_id, ctrl)


def test_dashboard_events_stay_alive_while_paused(tmp_path, monkeypatch):
    db, _cfg_path, client = _make_web_app(tmp_path)
    sleeps = []

    async def fake_sleep(secs):
        sleeps.append(secs)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    with State(db) as st:
        rid = st.start_run({"fantasy": 2})
        st.set_run_status(rid, "paused")

    route = next(r for r in client.app.routes if getattr(r, "path", "") == "/dashboard/events")

    async def collect():
        resp = await route.endpoint(poll_seconds=0.01)
        chunks = []
        async for chunk in resp.body_iterator:
            chunks.append(chunk)
            if len(chunks) == 2:
                with State(db) as st:
                    st.finish_run(rid, "stopped", "stopped by user")
        return chunks

    chunks = asyncio.run(collect())
    assert len(chunks) == 3
    assert sleeps
    assert "paused" in chunks[1]
    assert "stopped" in chunks[2]


def test_dashboard_renders_active_details_and_hides_finished_from_top(tmp_path):
    db, _cfg_path, client = _make_web_app(tmp_path)
    with State(db) as st:
        bid = st.add_batch("en", "Winter", "2026-12-21 Winter")
        finished_id = st.start_run({"fantasy": 2}, bid)
        st.finish_run(finished_id, "short", "fantasy: found 0 of 2")

        page = client.get("/dashboard").text
        assert "No run is currently active" in page
        assert "Top up" not in page
        assert f"Run #{finished_id}" in page

        # Start an active run with rich book states
        rid = st.start_run({"fantasy": 3}, bid)
        rev_id = st.add_novel(url="https://novelfull.com/rev", site="novelfull.com", title="Reviewing Now", author="Alice")
        dl_id = st.add_novel(url="https://novelfull.com/dl", site="novelfull.com", title="Downloading Book", author="Bob")
        q_id = st.add_novel(url="https://novelfull.com/q", site="novelfull.com", title="Queued Book")
        done_id = st.add_novel(url="https://novelfull.com/done", site="novelfull.com", title="Inbox Book", file_path="/tmp/a.epub")
        man_id = st.add_novel(url="https://novelfull.com/man", site="novelfull.com", title="Manual Book")
        rej_id = st.add_novel(url="https://novelfull.com/rej", site="novelfull.com", title="Rejected Book")

        st.set_state(dl_id, "approved", "AI 8.2 (sonnet)")
        st.add_score(dl_id, "sonnet", {"prose": 8, "pacing": 9}, 8.2, "Strong worldbuilding and pacing")
        st.set_stage(dl_id, "stage5", "pass", "Strong worldbuilding and pacing", {"total": 8.2, "model": "sonnet", "red_flags": ["slow intro"]})

        st.set_state(q_id, "approved", "AI 7.5 (haiku)")
        st.set_state(done_id, "inbox", "AI 9.0 (opus)")
        st.set_state(man_id, "approved", "AI 7.9 (haiku)")
        st.set_stage(man_id, "manual", "hold", "no free copy found")

        st.add_score(rej_id, "haiku", {"prose": 3}, 3.1, "Flat dialogue throughout")
        st.set_stage(rej_id, "stage5", "reject", "Flat dialogue throughout", {"total": 3.1, "model": "haiku", "red_flags": ["telling"]})
        st.set_state(rej_id, "rejected", "stage5: Flat dialogue throughout")

    ctrl = runner.RunControl(language="en", sites=["novelfull.com"])
    ctrl.mark_touched(rev_id)
    ctrl.set_activity("Reviewing \u201cReviewing Now\u201d \u2014 AI review",
                      category="fantasy", book_id=rev_id, book_title="Reviewing Now", book_stage="AI review")
    ctrl.mark_download_started(dl_id)
    ctrl.mark_download_queued(q_id)
    runner.register_control(rid, ctrl)
    try:
        html = client.get("/dashboard").text
        assert f"Current run &middot; English &middot; #{rid}" in html
        assert f'action="/run/{rid}/pause"' in html
        assert f'action="/run/{rid}/stop"' in html
        assert "Top up" not in html
        assert "2026-12-21 Winter" in html
        assert "Strong worldbuilding and pacing" in html
        assert "prose: 8, pacing: 9" in html
        assert "Red flags: slow intro" in html
        assert "Reviewing: AI review" in html
        assert "Downloading&hellip;" in html
        assert "Queued (not started)" in html
        assert "Downloaded (in inbox)" in html
        assert 'href="/manual"' in html
        assert "no free copy found" not in html   # the long reason is on the manual list, not in this narrow column
        for name in ("books", "rejected"):        # each list of a run folds on its own
            assert f'<details class="run-list" data-fold="{rid}:{name}" open>' in html
        assert "Flat dialogue throughout" in html
        assert "Red flags: telling" in html
        assert "Not downloaded" in html
    finally:
        runner.unregister_control(rid, ctrl)


def test_a_long_rejected_list_shows_its_newest_and_folds_the_rest(tmp_path):
    db, _cfg_path, client = _make_web_app(tmp_path)
    with State(db) as st:
        rid = st.start_run({"fantasy": 3}, st.add_batch("en", "Winter", "2026-12-21 Winter"))
        for i in range(53):
            nid = st.add_novel(url=f"https://novelfull.com/r{i}", site="novelfull.com", title=f"Reject {i:02d}")
            st.set_state(nid, "rejected", "stage1: too short")
    ctrl = runner.RunControl(language="en", sites=["novelfull.com"])
    runner.register_control(rid, ctrl)
    try:
        html = client.get("/dashboard").text
    finally:
        runner.unregister_control(rid, ctrl)
    assert "Rejected: 53" in html
    older = html.index(f'data-fold="{rid}:rejected-older">')        # folded until you open it
    assert "The 3 rejected before these" in html
    assert html.count("Reject ", 0, older) == 50 and html.count("Reject ", older) == 3
    assert html.index("Reject 52") < older < html.index("Reject 02")   # the newest come first

