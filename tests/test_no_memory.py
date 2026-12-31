"""Windows out of memory: lncrawl cannot be started for a while, which is nobody's fault."""
import os
import subprocess
import threading
import time

import pytest

from novel_review import engine, memory, runner, russian_sources
from novel_review.web import app
from tests.test_runner import FANTASY, FakeReviewer, World, cand

NO_MEMORY = 0xC000012D


class Lncrawl:
    """Stands in for the program: the first `fail` starts end as they did when Windows was full."""

    def __init__(self, monkeypatch, fail=1, how=NO_MEMORY):
        self.fail, self.how, self.starts, self.pauses = fail, how, 0, 0
        monkeypatch.setattr(engine, "find_lncrawl", lambda exe: "lncrawl")
        monkeypatch.setattr(engine, "_ensure_crawlers", lambda: None)
        monkeypatch.setattr(engine, "_execute", self.execute)
        monkeypatch.setattr(runner, "_pause", self.pause)

    def pause(self, seconds):
        self.pauses += 1

    def execute(self, cmd, **kw):
        self.starts += 1
        if self.starts > self.fail:
            return subprocess.CompletedProcess(cmd, 0, "done", "")
        if isinstance(self.how, OSError):
            raise self.how
        return subprocess.CompletedProcess(cmd, self.how, "", "")

    def around(self, real):
        """`real` (a fake sampler or downloader) behind one lncrawl run."""
        def call(*args, **kw):
            engine._run_full(["crawl"], None, 1)
            return real(*args, **kw)
        return call


def world(tmp_path):
    return World(tmp_path, [cand(FANTASY[0], "Fantasy")])


def run(w):
    ctrl = runner.RunControl()
    s = w.run({"fantasy": 1}, FakeReviewer(), control=ctrl)
    return s, [text for _, text in ctrl.snapshot()["events"]]


def errors(w):
    return w.state.db.execute("SELECT COUNT(*) FROM stage_results WHERE stage='error'").fetchone()[0]


def waiter(seen):
    def wait(seconds, error):
        seen.append(seconds)
        return True
    return wait


@pytest.mark.parametrize("how", [NO_MEMORY, 0xC0000017, OSError(12, "no memory"),
                                 OSError(22, "paging file too small", None, 1455)])
def test_a_program_that_cannot_be_started_is_tried_again(monkeypatch, how):
    if getattr(how, "errno", None) == 22 and os.name != "nt":
        pytest.skip("Windows error numbers")
    fake, seen = Lncrawl(monkeypatch, fail=2, how=how), []
    with engine.waiting_with(waiter(seen)):
        assert engine._run_full(["crawl"], None, 1)[0] == "done"
    assert fake.starts == 3 and seen == [15, 30]


def test_the_error_of_a_part_lncrawl_could_not_load_counts_too(monkeypatch):
    Lncrawl(monkeypatch, fail=0)
    said = "OSError: [WinError 1455] The paging file is too small for this operation to complete"
    results = iter([subprocess.CompletedProcess([], 1, "", said), subprocess.CompletedProcess([], 0, "done", "")])
    monkeypatch.setattr(engine, "_execute", lambda cmd, **kw: next(results))
    with engine.waiting_with(waiter([])):
        assert engine._run_full(["crawl"], None, 1)[0] == "done"


def test_other_failures_are_not_waited_for(monkeypatch):
    Lncrawl(monkeypatch, how=1)
    with engine.waiting_with(waiter(seen := [])), pytest.raises(engine.EngineError, match="failed \\(1\\)"):
        engine._run_full(["crawl"], None, 1)
    Lncrawl(monkeypatch, how=FileNotFoundError(2, "not there"))
    with engine.waiting_with(waiter(seen)), pytest.raises(FileNotFoundError):
        engine._run_full(["crawl"], None, 1)
    assert seen == []


def test_without_a_run_the_wait_is_short_and_a_download_is_not_started_again(monkeypatch, tmp_path):
    fake, slept = Lncrawl(monkeypatch, fail=100), []
    monkeypatch.setattr(engine.time, "sleep", slept.append)
    with pytest.raises(engine.CannotStart):
        engine.download("https://example.com/n", tmp_path)
    assert slept == [15, 30, 60] and fake.starts == 4


@pytest.mark.skipif(os.name != "nt", reason="Windows error boxes")
def test_lncrawl_is_started_without_the_windows_error_box(monkeypatch):
    import ctypes
    Lncrawl(monkeypatch, fail=0)
    engine._run_full(["crawl"], None, 1)
    assert ctypes.windll.kernel32.GetErrorMode() & 0x0001


@pytest.mark.parametrize("step", ["sample", "download"])
def test_a_run_waits_for_memory_and_holds_nothing_against_the_book(tmp_path, monkeypatch, step):
    w, fake = world(tmp_path), Lncrawl(monkeypatch, fail=1)
    setattr(w, step, fake.around(getattr(w, step)))
    s, events = run(w)
    assert s.downloaded == [FANTASY[0]] and not s.errors and errors(w) == 0
    assert fake.starts == 2 and fake.pauses >= 60
    assert any("waits for virtual memory" in e or "waiting for virtual memory" in e for e in events)
    assert not any("failed" in e for e in events)


def test_the_live_state_says_that_the_run_waits(tmp_path, monkeypatch):
    w, fake = world(tmp_path), Lncrawl(monkeypatch, fail=1)
    ctrl, seen = runner.RunControl(), []
    monkeypatch.setattr(runner, "_pause", lambda s: seen.append(ctrl.snapshot()["activity"]))
    w.sample = fake.around(w.sample)
    w.run({"fantasy": 1}, FakeReviewer(), control=ctrl)
    assert seen[0].startswith("Windows is out of virtual memory")
    assert not ctrl.snapshot()["activity"].startswith("Windows is out of virtual memory")


@pytest.mark.parametrize("step", ["sample", "download"])
def test_a_run_stops_when_memory_does_not_come_back(tmp_path, monkeypatch, step):
    w, fake = world(tmp_path), Lncrawl(monkeypatch, fail=1000)
    setattr(w, step, fake.around(getattr(w, step)))
    s, _events = run(w)
    assert fake.starts == len(engine.MEMORY_WAITS) + 1
    assert errors(w) == 0 and not s.downloaded and not s.manual
    if step == "sample":
        assert any(e.startswith("run stopped") for e in s.errors)


@pytest.mark.parametrize("step", ["sample", "download"])
def test_stop_ends_the_wait(tmp_path, monkeypatch, step):
    w, fake = world(tmp_path), Lncrawl(monkeypatch, fail=1000)
    ctrl = runner.RunControl()
    monkeypatch.setattr(runner, "_pause", lambda s: ctrl.stop())
    setattr(w, step, fake.around(getattr(w, step)))
    w.run({"fantasy": 1}, FakeReviewer(), control=ctrl)
    assert fake.starts == 1 and errors(w) == 0


def test_download_now_records_nothing_against_the_book(tmp_path, monkeypatch):
    w = world(tmp_path)

    def cannot(url, out_dir, rate_limit=None):
        raise engine.CannotStart("Windows could not start lncrawl")

    w.download = cannot
    run(w)
    nid = w.state.db.execute("SELECT id FROM novels").fetchone()[0]
    with pytest.raises(engine.CannotStart):
        runner.download_now(w.state, w.cfg, nid, cannot)
    assert errors(w) == 0


def test_a_free_book_is_not_looked_for_elsewhere(tmp_path, monkeypatch):
    monkeypatch.setattr(russian_sources, "author_today_details", lambda url, get=None: {})
    monkeypatch.setattr(russian_sources, "author_today_is_free", lambda details: True)
    monkeypatch.setattr(russian_sources, "fetch_free_epub", lambda *a, **kw: pytest.fail("asked a mirror"))
    w = world(tmp_path)

    def cannot(url, out_dir, rate_limit=None):
        raise engine.CannotStart("Windows could not start lncrawl")

    row = {"url": "author.today/work/1", "source_url": "https://author.today/work/1", "title": "T", "author": "A"}
    with pytest.raises(engine.CannotStart):
        russian_sources.download_russian(w.cfg, row, cannot, tmp_path)


def test_download_now_in_the_web_app_records_nothing_either(tmp_path, monkeypatch):
    w, nid = world(tmp_path), 1
    run(w)
    done = threading.Event()

    def cannot(*args, **kw):
        done.set()
        raise engine.CannotStart("Windows could not start lncrawl")

    monkeypatch.setattr(app, "load_config", lambda path: w.cfg)
    monkeypatch.setattr(app, "configs_by_language", lambda path: {})
    monkeypatch.setattr(runner, "download_now", cannot)
    monkeypatch.setattr(app, "_REFUSED", {})
    app.default_downloader(w.state_path, None, nid)
    assert done.wait(10)
    for _ in range(100):
        if not app._is_downloading(nid):
            break
        time.sleep(0.05)
    assert "could not start" in app._REFUSED[nid] and errors(w) == 0


def test_the_log_says_what_held_the_memory(monkeypatch, caplog):
    Lncrawl(monkeypatch, fail=1)
    monkeypatch.setattr(engine.memory, "report", lambda: "most held by node.exe 5.8 GB")
    with engine.waiting_with(waiter([])):
        engine._run_full(["crawl"], None, 1)
    assert "when lncrawl could not be started: most held by node.exe 5.8 GB" in caplog.text


@pytest.mark.skipif(os.name != "nt", reason="Windows memory")
def test_the_memory_report_names_the_programs_and_their_sizes():
    found = memory.processes()
    mine = [private for name, private in found if name.lower().startswith("python")]
    assert len(found) > 10 and mine and max(mine) > 5 << 20
    said = memory.report()
    assert said.startswith("commit memory free ") and "most held by " in said and "could not be read" not in said


def test_a_memory_report_that_cannot_be_made_does_not_add_a_failure(monkeypatch):
    def broken():
        raise OSError("refused")

    monkeypatch.setattr(memory, "processes", broken)
    assert memory.report() == "" or "could not be read: refused" in memory.report()


ARGON = ("  File \"argon2.py\", line 671, in _adapt_backend_error\n"
         "ValueError: malformed argon2 hash (argon2_cffi reported: Memory allocation error: hash=None)\n")


@pytest.mark.parametrize("said", [ARGON, "Traceback (most recent call last):\n  ...\nMemoryError\n",
                                  "MemoryError: cannot allocate\n"])
def test_lncrawl_that_ran_out_of_memory_is_tried_again(monkeypatch, said):
    Lncrawl(monkeypatch, fail=0)
    results = iter([subprocess.CompletedProcess([], 1, "", said), subprocess.CompletedProcess([], 0, "done", "")])
    monkeypatch.setattr(engine, "_execute", lambda cmd, **kw: next(results))
    with engine.waiting_with(waiter(seen := [])):
        assert engine._run_full(["crawl"], None, 1)[0] == "done"
    assert seen == [15]


def test_a_traceback_that_only_shows_the_word_memory_error_is_an_ordinary_failure(monkeypatch):
    Lncrawl(monkeypatch, fail=0)
    said = "│    except MemoryError:    │\nValueError: the page has no chapters\n"
    monkeypatch.setattr(engine, "_execute", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", said))
    with engine.waiting_with(waiter(seen := [])), pytest.raises(engine.EngineError, match="no chapters"):
        engine._run_full(["crawl"], None, 1)
    assert seen == []
