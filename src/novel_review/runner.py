"""A run (PLAN 3a, stage 6): fill each category's quota, best-rated candidates first, spending AI
money only on novels that are not duplicates. Idempotent and resumable: states rejected, inbox,
discarded and downloaded are never reviewed or downloaded again, and an 'approved' novel
without a file is downloaded without a new review."""
from __future__ import annotations

import inspect
import logging
import os
import re
import shutil
import threading
import time
import uuid
import zipfile
from collections import Counter, deque
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_futures
from dataclasses import dataclass, field
from pathlib import Path

import anthropic

from . import adding, cycle_store, discovery, engine, library, redirect, russian_sources, samlib
from .ai_review import AIFatal
from .config import Config
from .cycles import Fetched
from .dedup import check_duplicate, fetch_url, normalize_url, pick_balanced, pick_preferred
from .discovery import lncrawl_search
from .filters import Candidate, bayesian_rating, matching_categories
from .pipeline import apply_batch_answer, review_novel
from .site_health import SiteHealth, is_book_problem, plain
from .sources_index import SourceIndex, default_index_path, host_of
from .state import State, _now

log = logging.getLogger(__name__)

BATCH_SIZE = 500   # Opus requests per batch (the API allows far more; prompts are large)
PAID_HOSTS = russian_sources.PAID_HOSTS   # reviewed there; free works download directly, paid fall back
_TAKEN = ("inbox", "downloaded", "discarded", "read")
_DONE = ("rejected", *_TAKEN)
UNKNOWN_CHAPTERS = 500   # what a book counts for in a site's queue when its chapter count is unknown
MAX_ERROR_ATTEMPTS = 6    # a run tries a failing book twice, so this is three runs
_pause = time.sleep   # tests replace this
# seconds to wait before each new try when the Anthropic API cannot be reached: about an hour in
# all, after which the run stops
_API_WAITS = (15, 30, 60, 120) + (300,) * 11
# ... and when it answers that it is overloaded, out of order or that we ask too fast: no fault of the book either
_API_DOWN = (anthropic.APIConnectionError, anthropic.RateLimitError, anthropic.InternalServerError)


def _error_exhausted(state: State, nid: int) -> bool:
    """True when `nid` failed permanently or reached `MAX_ERROR_ATTEMPTS` without manual reset."""
    row = state.get_stage(nid, "error")
    if not row:
        return False
    data = row["data"]
    return bool(data.get("permanent") or data.get("attempts", 0) >= MAX_ERROR_ATTEMPTS)


class RunLocked(RuntimeError):
    """Another run holds the lock file."""


class RunStopped(Exception):
    """Raised internally when the user stops a run."""


_UNSET = object()


class RunControl:
    """Thread-safe pause/resume/stop control and live activity tracking for one run."""

    def __init__(self, language: str = "en", sites: list[str] | None = None) -> None:
        self._lock = threading.Lock()
        self._not_paused = threading.Event()
        self._not_paused.set()
        self._stopped = threading.Event()
        self.run_id: int | None = None
        self.owner = ""   # what its claims on books are filed under
        self.language = language
        self.sites: list[str] = list(sites or [])
        self._paused_entered = False
        self._activity = "Starting run\u2026"
        self._activity_since = _now()
        self._events: deque[tuple[str, str]] = deque(maxlen=50)   # (when, what), newest last
        self._problems: dict[str, str] = {}   # site -> why the run is not using it now
        self._current_category = ""
        self._current_book_id: int | None = None
        self._current_book_title = ""
        self._current_book_stage = ""
        self._queued_downloads: set[int] = set()
        self._active_downloads: set[int] = set()
        self._cycle_progress: dict[int, tuple[int, int, str]] = {}   # cycle -> (book it is at, of how many, its title)
        self._touched_books: list[int] = []
        self._touched_set: set[int] = set()
        self._version = 0
        self._retry: list[int] = []   # failed books you asked this run to try again
        self._downloads: list[int] = []   # books put back into a run, to download without a review
        self._edited: list[str] = []      # categories whose number you changed while the run was going
        self._on_way: dict[int, str] = {}   # accepted book -> category, from its download's start until it is counted
        self.categories: frozenset[str] | None = None   # what the run's own config has (it is read at the start)

    def request_edit(self, categories: list[str]) -> None:
        """Tell the run that its numbers for these categories were changed in the database."""
        with self._lock:
            self._edited += [c for c in categories if c not in self._edited]

    def take_edits(self) -> list[str]:
        with self._lock:
            cats, self._edited = self._edited, []
            return cats

    def edited(self) -> bool:
        with self._lock:
            return bool(self._edited)

    def set_on_way(self, nid: int, category: str | None) -> None:
        with self._lock:
            if category is None:
                self._on_way.pop(nid, None)
            else:
                self._on_way[nid] = category

    def on_way(self) -> dict[int, str]:
        with self._lock:
            return dict(self._on_way)

    def request_retry(self, ids: list[int]) -> None:
        """Have the run try these failed books again, on top of its numbers, when its other books are done."""
        with self._lock:
            self._retry += [i for i in ids if i not in self._retry]

    def request_download(self, nid: int) -> None:
        """Have the run download this book, which you put back into it or into an earlier run."""
        with self._lock:
            if nid not in self._downloads:
                self._downloads.append(nid)

    def take_downloads(self) -> list[int]:
        with self._lock:
            ids, self._downloads = self._downloads, []
            return ids

    def take_retries(self) -> list[int]:
        with self._lock:
            ids, self._retry = self._retry, []
            return ids

    def pause(self) -> bool:
        with self._lock:
            if self._stopped.is_set():
                return False
            self._not_paused.clear()
            self._version += 1
            return True

    def resume(self) -> bool:
        with self._lock:
            if self._stopped.is_set():
                return False
            self._paused_entered = False
            self._not_paused.set()
            self._version += 1
            return True

    def stop(self) -> bool:
        with self._lock:
            if self._stopped.is_set():
                return False
            self._stopped.set()
            self._paused_entered = False
            self._not_paused.set()
            self._activity = "Stopping run\u2026"
            self._version += 1
            return True

    def is_paused(self) -> bool:
        return not self._not_paused.is_set() and not self._stopped.is_set()

    def is_stopped(self) -> bool:
        return self._stopped.is_set()

    def wait_if_paused_worker(self) -> bool:
        """Worker-safe pause wait (no SQLite access). Returns False if stopped."""
        while not self._not_paused.is_set() and not self._stopped.is_set():
            self._not_paused.wait(timeout=0.25)
        return not self._stopped.is_set()

    def checkpoint(self, state: State, run_id: int,
                   on_pause_wait: Callable[[], None] | None = None) -> None:
        if self._stopped.is_set():
            raise RunStopped()
        if self._not_paused.is_set():
            return
        with self._lock:
            if self._stopped.is_set():
                raise RunStopped()
            if self._not_paused.is_set():
                return
            self._paused_entered = True
            prev_activity = self._activity
            self._activity = "Paused"
            self._version += 1
        state.set_run_status(run_id, "paused")
        while not self._not_paused.is_set() and not self._stopped.is_set():
            if on_pause_wait is not None:
                on_pause_wait()
            self._not_paused.wait(timeout=0.25)
        with self._lock:
            self._paused_entered = False
            if self._stopped.is_set():
                self._activity = "Stopping run\u2026"
                self._version += 1
                raise RunStopped()
            self._activity = prev_activity
            self._version += 1
        state.set_run_status(run_id, "running")

    def add_event(self, text: str) -> None:
        with self._lock:
            self._events.append((_now(), text))
            self._version += 1

    def set_problems(self, problems: dict[str, str]) -> None:
        with self._lock:
            self._problems = dict(problems)
            self._version += 1

    def set_activity(self, text: str, *, category=_UNSET, book_id=_UNSET,
                     book_title=_UNSET, book_stage=_UNSET) -> None:
        with self._lock:
            if text != self._activity:
                self._activity_since = _now()
            self._activity = text
            if category is not _UNSET:
                self._current_category = category
            if book_id is not _UNSET:
                self._current_book_id = book_id
            if book_title is not _UNSET:
                self._current_book_title = book_title
            if book_stage is not _UNSET:
                self._current_book_stage = book_stage
            self._version += 1

    def clear_current_book(self) -> None:
        with self._lock:
            self._current_book_id = None
            self._current_book_title = ""
            self._current_book_stage = ""
            self._version += 1

    def mark_touched(self, nid: int) -> None:
        with self._lock:
            if nid not in self._touched_set:
                self._touched_set.add(nid)
                self._touched_books.append(nid)
                self._version += 1

    def mark_download_queued(self, nid: int) -> None:
        with self._lock:
            if nid not in self._active_downloads:
                self._queued_downloads.add(nid)
                self._version += 1

    def mark_download_started(self, nid: int) -> None:
        with self._lock:
            self._queued_downloads.discard(nid)
            self._active_downloads.add(nid)
            self._version += 1

    def set_cycle_progress(self, nid: int, at: int, of: int, title: str) -> None:
        with self._lock:
            self._cycle_progress[nid] = (at, of, title)
            self._version += 1

    def mark_download_finished(self, nid: int) -> None:
        with self._lock:
            self._cycle_progress.pop(nid, None)
            changed = nid in self._queued_downloads or nid in self._active_downloads
            self._queued_downloads.discard(nid)
            self._active_downloads.discard(nid)
            if changed:
                self._version += 1

    def snapshot(self) -> dict:
        with self._lock:
            paused = not self._not_paused.is_set() and not self._stopped.is_set()
            stopping = self._stopped.is_set()
            return {
                "activity": self._activity,
                "activity_since": self._activity_since,
                "events": list(self._events),
                "problems": dict(self._problems),
                "paused": paused,
                "pausing": paused and not self._paused_entered,
                "stopping": stopping,
                "current_category": self._current_category,
                "current_book_id": self._current_book_id,
                "current_book_title": self._current_book_title,
                "current_book_stage": self._current_book_stage,
                "queued_downloads": frozenset(self._queued_downloads),
                "active_downloads": frozenset(self._active_downloads),
                "cycle_progress": dict(self._cycle_progress),
                "touched_books": list(self._touched_books),
                "sites": list(self.sites),
                "version": self._version,
            }


_ACTIVE_LOCK = threading.Lock()
_ACTIVE_RUNS: dict[int, RunControl] = {}


def register_control(run_id: int, control: RunControl) -> None:
    with _ACTIVE_LOCK:
        control.run_id = run_id
        _ACTIVE_RUNS[run_id] = control


def unregister_control(run_id: int, control: RunControl) -> None:
    with _ACTIVE_LOCK:
        if _ACTIVE_RUNS.get(run_id) is control:
            _ACTIVE_RUNS.pop(run_id, None)


def get_control(run_id: int) -> RunControl | None:
    with _ACTIVE_LOCK:
        return _ACTIVE_RUNS.get(run_id)


def live_versions() -> dict[int, int]:
    """{run: a number that goes up with every change of what the run shows}, for the runs going here."""
    with _ACTIVE_LOCK:
        return {rid: ctrl._version for rid, ctrl in _ACTIVE_RUNS.items()}


def live_info(run_id: int) -> dict | None:
    ctrl = get_control(run_id)
    return ctrl.snapshot() if ctrl is not None else None


def pause_run(run_id: int, state: State | None = None) -> bool:
    ctrl = get_control(run_id)
    if ctrl is None or not ctrl.pause():
        return False
    if state is not None:
        state.set_run_status(run_id, "paused")
    return True


def resume_run(run_id: int, state: State | None = None) -> bool:
    ctrl = get_control(run_id)
    if ctrl is None or not ctrl.resume():
        return False
    if state is not None:
        state.set_run_status(run_id, "running")
    return True


def stop_run(run_id: int, state: State | None = None) -> bool:
    ctrl = get_control(run_id)
    if ctrl is None:
        return False
    return ctrl.stop()


@dataclass
class RunSummary:
    run_id: int
    quotas: dict[str, tuple[int, int]] = field(default_factory=dict)   # category -> (got, wanted)
    rejections: dict[str, Counter] = field(default_factory=dict)       # category -> reason counts
    downloaded: list[str] = field(default_factory=list)
    manual: list[str] = field(default_factory=list)                    # accepted, no free copy found
    duplicates: int = 0
    held: int = 0
    pending: dict[str, int] = field(default_factory=dict)             # category -> waiting for Opus
    usage: str = ""
    no_ai: bool = False                                               # no API key: nothing was reviewed by AI
    errors: list[str] = field(default_factory=list)

    def text(self) -> str:
        lines = []
        if self.no_ai:
            lines.append("no AI key: the books were downloaded without an AI review, for you to judge")
        for cat, (got, wanted) in self.quotas.items():
            line = f"{cat}: got {got} of {wanted}" if got >= wanted else f"{cat}: found {got} of {wanted}"
            if got < wanted and self.rejections.get(cat):
                top = ", ".join(f"{r} x{n}" for r, n in self.rejections[cat].most_common(3))
                line += f" (main rejection reasons: {top})"
            if self.pending.get(cat):
                line += (f" ({self.pending[cat]} waiting for the second-opinion batch; start a new "
                         "run once it has finished)")
            lines.append(line)
        if self.manual:
            lines.append(f"{len(self.manual)} accepted but no free copy found: they are on the manual "
                         "list (get the files yourself, then import them)")
        if self.duplicates:
            lines.append(f"{self.duplicates} duplicates skipped")
        if self.held:
            lines.append(f"{self.held} held (possible duplicate or AI unavailable)")
        if self.usage:
            lines.append(self.usage)
        lines += [f"error: {e}" for e in self.errors]
        return "\n".join(lines)


def lock_file(cfg: Config, language: str | None = None) -> Path:
    """The run lock of a language. English keeps `_run.lock`; Russian has `_run.ru.lock`. A run
    only keeps out other runs of its own language, so an English and a Russian run can go together."""
    lang = language or getattr(cfg, "language", "en")
    return Path(cfg.download.library_dir) / ("_run.lock" if lang == "en" else f"_run.{lang}.lock")


def novel_language(row: dict, cfgs=()) -> str:
    """The language of a stored novel: that of the config that lists its site, else Russian for the
    author.today family and English for the rest. (No column: the site tells.)"""
    host = host_of(row["url"])
    for c in cfgs:
        if host in {host_of(h) for h in (*c.sites, *c.off_sites)}:
            return getattr(c, "language", "en")
    return "ru" if host in russian_sources.RU_HOSTS else "en"


def run_language(state: State, run_id: int, cfgs=()) -> str:
    """The language of a stored run: that of the config which has its categories, else Russian when
    every category ends in -ru (the naming of config.ru.yaml), else English."""
    cats = {r[0] for r in state.db.execute("SELECT category FROM run_quotas WHERE run_id=?", (run_id,))}
    for c in cfgs:
        if cats and cats <= set(c.categories):
            return getattr(c, "language", "en")
    return "ru" if cats and all(c.endswith("-ru") for c in cats) else "en"


def rejecting_run(state: State, novel: dict, cfgs=()) -> int | None:
    """The run that rejected the book: the run of its language that was going when it was
    rejected, the one of the book's own folder before any other. None when no run was."""
    if novel["state"] != "rejected":
        return None
    lang = library.book_language(state, novel, cfgs)
    rows = [r for r in state.db.execute(
        "SELECT id, batch_id FROM runs WHERE started <= ? AND (finished IS NULL OR finished >= ?) "
        "ORDER BY id DESC", (novel["updated"], novel["updated"])).fetchall()
        if run_language(state, r["id"], cfgs) == lang]
    own = [r for r in rows if r["batch_id"] == novel["batch_id"]]
    return (own or rows)[0]["id"] if rows else None


def _live_run(run_id: int, language: str) -> RunControl | None:
    """The control of a run going in this process that can download a book of `language`: the
    book's own run if it is going."""
    with _ACTIVE_LOCK:
        runs = [c for c in _ACTIVE_RUNS.values() if c.language == language and not c.is_stopped()]
        return next((c for c in runs if c.run_id == run_id), runs[0] if runs else None)


def _own_unfinished(state: State, cfg: Config) -> list[int]:
    """Ids of the runs marked 'running' or 'paused' that belong to this config: every category they were
    started for is one of its own (a run with no category belongs to everyone), or, when a category
    was taken out of the config since, the run is of its language."""
    own = set(cfg.categories)
    ids = []
    for (rid,) in state.db.execute("SELECT id FROM runs WHERE status IN ('running', 'paused')").fetchall():
        cats = {r[0] for r in state.db.execute("SELECT category FROM run_quotas WHERE run_id=?", (rid,))}
        batch = state.get_batch(state.get_run(rid)["batch_id"])
        lang = batch["language"] if batch else run_language(state, rid, [cfg])
        if cats <= own or lang == getattr(cfg, "language", "en"):
            ids.append(rid)
    return ids


INTERRUPTED = "interrupted: the app was closed before the run finished"


def _keep_own_runs(state: State, cfg: Config, lock: Path) -> int:
    """Runs of this config whose process is gone are left paused, to be continued with `resume_id`
    (others may be mid-run). Returns how many were still marked 'running'."""
    ids = [i for i in _own_unfinished(state, cfg) if state.get_run(i)["status"] == "running"]
    # read after the ids: a run has its marker before it is stored, so none of these can be missing one
    live = {run_id for *_, run_id in _marks(lock)}
    if None in live:
        return 0   # one is just starting and has no number yet: leave all for the next time
    ids = [i for i in ids if i not in live]
    with state.db:
        state.db.executemany("UPDATE runs SET status='paused', summary=? WHERE id=?",
                             [(INTERRUPTED, i) for i in ids])
    return len(ids)


def _drop(path: Path) -> None:
    """Remove a marker or lock. Windows refuses while someone is reading it: tried again."""
    for _ in range(50):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            time.sleep(0.02)
    log.warning("could not remove %s", path)


def _held(path: Path) -> int | None:
    """The pid in a lock or run marker whose process lives, else None."""
    try:
        pid = int(path.read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None
    return pid if _pid_alive(pid) else None


def _marks(lock: Path) -> list[tuple[Path, int, int | None]]:
    """The runs going beside this lock, of any process: (marker file, pid, run id). Every run has a
    marker of its own, so that runs go side by side; one left by a dead process is removed."""
    found = []
    for path in sorted(lock.parent.glob(f"{lock.stem}.run-*.lock")):
        try:
            words = path.read_text().split()
            pid, run_id = int(words[0]), int(words[1]) if len(words) > 1 else None
        except (OSError, ValueError, IndexError):
            continue   # gone, or being written
        if _pid_alive(pid):
            found.append((path, pid, run_id))
        else:
            _drop(path)
    return found


def _mark_run(lock: Path, resume_id: int | None) -> Path:
    """Note that a run is going. RunLocked when the run to continue is going already."""
    lock.parent.mkdir(parents=True, exist_ok=True)
    with _ACTIVE_LOCK:   # two clicks on Continue must not both get through
        if resume_id is not None and (resume_id in _ACTIVE_RUNS or any(r == resume_id for *_, r in _marks(lock))):
            raise RunLocked(f"run #{resume_id} is going already")
        mark = lock.with_name(f"{lock.stem}.run-{os.getpid()}-{uuid.uuid4().hex[:8]}.lock")
        mark.write_text(f"{os.getpid()} {resume_id or ''}")
    return mark


def run_live(cfg: Config, run_id: int) -> bool:
    """True when a live process is working on this run."""
    return any(r == run_id for *_, r in _marks(lock_file(cfg)))


def recover_interrupted(state: State, cfg: Config, lock_path: str | Path | None = None) -> bool:
    """Leave this config's runs still marked 'running' as paused when no live process works on them
    (a crash, a reboot, a killed task). Returns True when there were any."""
    lock = Path(lock_path) if lock_path else lock_file(cfg)
    if _held(lock) is not None:
        return False
    return bool(_keep_own_runs(state, cfg, lock))


def release_on_exit(state: State, cfg: Config, lock_path: str | Path | None = None) -> bool:
    """For a process about to exit: if this process has runs or a download going (they are about
    to die with it), leave the runs paused and drop their markers and the lock, so
    a reused pid cannot make them look alive. What other processes hold is left alone."""
    lock = Path(lock_path) if lock_path else lock_file(cfg)
    mine = [path for path, pid, _ in _marks(lock) if pid == os.getpid()]
    if _held(lock) == os.getpid():
        mine.append(lock)
    if not mine:
        return False
    for path in mine:
        _drop(path)
    _keep_own_runs(state, cfg, lock)
    return True


def run_active(cfg: Config, lock_path: str | Path | None = None) -> bool:
    """True when a live process has a run or a download going, of any language (so closing the app
    would kill work); with `lock_path`, of that lock's language."""
    if lock_path:
        lock = Path(lock_path)
        return _held(lock) is not None or bool(_marks(lock))
    return any(_held(path) is not None for path in Path(cfg.download.library_dir).glob("_run*.lock"))


def closing_interrupts(cfg: Config) -> bool:
    """Whether closing the app would cut off work of this config's run. A run that is paused, with no
    download still going, loses nothing: it is continued the next time."""
    if not run_active(cfg, lock_file(cfg)):
        return False
    with _ACTIVE_LOCK:
        here = [c.snapshot() for c in _ACTIVE_RUNS.values() if c.language == getattr(cfg, "language", "en")]
    return not here or any(not s["paused"] or s["pausing"] or s["active_downloads"] for s in here)


def manual_books(state: State) -> list[dict]:
    """Books the AI accepted whose file has to be fetched by hand (newest first)."""
    return [n for n in reversed(state.all_novels("approved"))
            if not n["file_path"] and state.get_stage(n["id"], "manual")]


def failed_books(state: State, cfg: Config, run_id: int) -> list[int]:
    """The books a run can be asked to try again: those of its language and categories whose review or
    download failed, not for good, on a site that is in use."""
    lang, cats = getattr(cfg, "language", "en"), set(state.quota_status(run_id))
    off = {host_of(h) for h in cfg.off_sites}
    sites = {host_of(h) for h in state.run_sites(run_id)}
    return [r["id"] for r in state.all_novels("candidate") + state.all_novels("approved")
            if state.get_stage(r["id"], "error") and not _error_exhausted(state, r["id"])
            and not state.get_stage(r["id"], "manual")
            and host_of(r["url"]) not in off and (not sites or host_of(r["url"]) in sites)
            and library.book_language(state, r, [cfg]) == lang
            and cats & set(matching_categories(Candidate.from_row(r), cfg))]


def replace_failed(state: State, cfg: Config, run_id: int, ids: list[int]) -> int:
    """Give up on these failed books (`failed_books`) and have the run look for one new book in place
    of each. The places the run still lacks are used first; its numbers go up only by what is left.
    Returns how many books were given up: one that is being downloaded now is left to finish."""
    ctrl = get_control(run_id)
    way = on_the_way(state, cfg, run_id)
    loading = ctrl.on_way() if ctrl else {}
    status = state.quota_status(run_id)
    lost: Counter = Counter()
    for nid in ids:
        if nid in loading:
            continue
        fits = matching_categories(Candidate.from_row(state.get_novel(nid)), cfg)
        lost[next(c for c in cfg.categories if c in status and c in fits)] += 1
        state.give_up_on_error(nid)
    for cat, n in lost.items():
        got, wanted = status[cat]
        extra = n - (wanted - got - way.get(cat, 0))
        if extra > 0:
            state.raise_quota(run_id, cat, extra)
    books = sum(lost.values())
    if ctrl is not None and books:
        ctrl.request_edit(list(lost))
        ctrl.add_event(f"looking for new books in place of {books} failed one{'s' if books > 1 else ''}")
    log.info("run #%s: replacing %s failed books", run_id, books)
    return books


def batch_busy(state: State, batch_id: int) -> bool:
    """Whether a run is working on this batch, or is paused in a live process (one left paused by a
    closed app is not: nothing writes to its folder)."""
    return any(status == "running" or get_control(rid) is not None for rid, status in state.db.execute(
        "SELECT id, status FROM runs WHERE batch_id=? AND finished IS NULL", (batch_id,)).fetchall())


def missing(state: State, run_id: int) -> dict[str, int]:
    """Category -> how many books the run is short of (what continuing it would look for)."""
    return {c: w - g for c, (g, w) in state.quota_status(run_id).items() if g < w}


def on_the_way(state: State, cfg: Config, run_id: int) -> dict[str, int]:
    """Per category of a run, its accepted books that are not counted yet: those being
    downloaded, and the approved ones of its folder that still wait for their download."""
    ctrl = get_control(run_id)
    way = ctrl.on_way() if ctrl else {}   # read before the counts: a book landing now is then seen twice, never missed
    status = state.quota_status(run_id)
    run, off = state.get_run(run_id), {host_of(h) for h in cfg.off_sites}
    waiting: Counter = Counter()
    for r in state.all_novels("approved"):
        if (r["id"] in way or r["file_path"] or r["run_id"] or r["batch_id"] is None
                or r["batch_id"] != run["batch_id"] or host_of(r["url"]) in off
                or state.get_stage(r["id"], "manual") or state.get_stage(r["id"], "error")):
            continue
        fits = matching_categories(Candidate.from_row(r), cfg)
        waiting.update([c for c in cfg.categories if c in status and c in fits][:1])
    out = {}
    loading = Counter(way.values())
    for cat, (got, wanted) in status.items():
        # approved books beyond the number (it was lowered before) do not hold it up
        room = max(0, wanted - got - loading[cat])
        out[cat] = loading[cat] + min(waiting[cat], room)
    return out


def spread(amount: int, shares: dict[str, int]) -> dict[str, int]:
    """`shares` with `amount` more books given out one by one, each to the category that has the fewest."""
    shares = dict(shares)
    for _ in range(amount if shares else 0):
        shares[min(shares, key=shares.__getitem__)] += 1
    return shares


def share_out(total: int, numbers: dict[str, int], at_least: dict[str, int]) -> dict[str, int]:
    """All numbers of a run that has a total: those you gave, and for the categories of `at_least` (their
    accepted books, 0 for a new run) as equal a share of the rest as there can be. ValueError says
    why the numbers do not fit the total."""
    for cat, n in numbers.items():
        if n > total:
            raise ValueError(f"{cat} cannot have {n} books: the total is {total}")
    given, needed = sum(numbers.values()), sum(at_least.values())
    if given > total:
        raise ValueError(f"the numbers of the categories add up to {given}, more than the total of {total}")
    if not at_least:
        if given < total:
            raise ValueError(f"every category has a number and they add up to {given}, not to the total of {total}: "
                             "leave a category empty to give it the rest")
        return dict(numbers)
    if given == total and not needed:
        raise ValueError(f"nothing of the total of {total} is left for {', '.join(at_least)}")
    if given + needed > total:
        raise ValueError(f"a total of {total} is too low: the numbers you gave and the books already accepted "
                         f"make {given + needed}")
    return {**numbers, **spread(total - given - needed, at_least)}


def edit_run(state: State, cfg: Config, run_id: int, changes: dict[str, int | None],
             total: int | None = None) -> str:
    """Change how many books an unfinished run looks for, add categories to it or take some out (0).
    None gives a category a share of the run's total: `total`, or the one it has. A run that is going takes the change up by itself. Returns what was changed; ValueError says
    why it cannot be."""
    run, ctrl = state.get_run(run_id), get_control(run_id)
    if run is None:
        raise ValueError(f"run #{run_id} not found")
    if run["status"] == "finished":
        raise ValueError(f"run #{run_id} is finished: it has all its books")
    if ctrl is not None and ctrl.is_stopped():
        raise ValueError(f"run #{run_id} is stopping: change it when it has stopped")
    if ctrl is None and run["status"] == "running":
        raise ValueError(f"run #{run_id} is not controlled by this server, so it cannot be changed here")
    before, was_shared = state.quota_status(run_id), state.shared_categories(run_id)
    old_total = sum(w for _, w in before.values())
    way = on_the_way(state, cfg, run_id)
    asked = {c: None if c in was_shared and c in cfg.categories else w for c, (_, w) in before.items()}
    changed = {c for c, n in changes.items() if c not in asked or asked[c] != n}
    asked.update(changes)
    shared = [c for c in cfg.categories if c in asked and asked[c] is None]
    numbers = {c: n for c, n in asked.items() if n is not None}
    if shared or total is not None:
        if total is None and not was_shared:
            raise ValueError(f"enter a number for {', '.join(shared)}, or a total for the run")
        if changed or total not in (None, old_total):
            numbers = share_out(old_total if total is None else total, numbers,
                                {c: before.get(c, (0, 0))[0] + way.get(c, 0) for c in shared})
        else:
            numbers = {c: w for c, (_, w) in before.items()}
    changes = {c: n for c, n in numbers.items()
               if n != before.get(c, (0, 0))[1] or (c in shared) != (c in was_shared) or (c in shared and c not in before)}
    if not changes:
        return ""
    for cat, n in changes.items():
        if n and cat not in cfg.categories:
            raise ValueError(f"'{cat}' is not a category of this run's language")
        if n and ctrl is not None and ctrl.categories is not None and cat not in ctrl.categories:
            raise ValueError(f"{cat} was added to the configuration after this run started: stop the run and "
                             "continue it to use the category")
    state.edit_quotas(run_id, changes, way, shared)
    said = [f"{c} removed" if not n and c not in shared else f"{c} added ({n})" if c not in before
            else f"{c} {before[c][1]} to {n}" for c, n in changes.items() if c not in before or n != before[c][1] or not n]
    new_total = sum(numbers.values())
    if shared and new_total != old_total:
        said.insert(0, f"total {old_total} to {new_total}")
    text = ", ".join(said) or f"the total of {new_total} stays"
    if ctrl is not None:
        ctrl.request_edit(list(changes))
        ctrl.add_event(f"numbers changed: {text}")
    elif not missing(state, run_id):   # nothing is left to continue
        state.finish_run(run_id, "finished", RunSummary(run_id, state.quota_status(run_id)).text())
    log.info("run #%s: numbers changed: %s", run_id, text)
    return text


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":  # os.kill(pid, 0) would send Ctrl+C there
        import ctypes
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return k32.GetLastError() == 5  # access denied: it exists, under another account
        try:
            code = ctypes.c_ulong()
            return bool(k32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _acquire(path: Path) -> None:
    """Take the lock of a download outside a run: it waits for every run, and for another such
    download. Create the lock file holding our pid. A lock left by a process that no longer exists
    (crash, reboot, killed task) is replaced; one we cannot read counts as held."""
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                pid = int(path.read_text().strip())
            except (OSError, ValueError):
                break
            if _pid_alive(pid):
                break
            path.unlink(missing_ok=True)
            continue
        with os.fdopen(fd, "w") as f:
            f.write(str(os.getpid()))
        if _marks(path):   # looked at only now: a run marks itself before it looks at the lock
            path.unlink(missing_ok=True)
            break
        return
    raise RunLocked(f"another run is in progress (lock file {path}); if none is, delete it")


def sample_novel(url: str, first: int = 3, last: int = 1):
    """The default sampler: the Russian sites natively (see `russian_sources.sample_russian`),
    every other site through lncrawl (`engine.sample`)."""
    return russian_sources.sample_russian(url, first=first, last=last)


def with_parts(state: State, row: dict) -> dict:
    """The row as a download needs it: a cycle's with its books."""
    return {**row, "parts": state.cycle_parts(row["id"])} if row["cycle"] else row


def fetch_parts(cfg: Config, row: dict, parts: list[dict], download_fn: Callable, tmp: Path,
                step: Callable[[int, int, str], None] | None = None) -> Fetched:
    """Fetch these books of the cycle `row` one after the other. One that cannot be had is noted, not
    raised; one that failed for another reason than having no free copy gets a second try. `step`
    is called before each book and may raise RunStopped."""
    got = Fetched()
    todo = list(parts)
    for second in (False, True):
        failed = []
        for p in todo:
            if step:
                step(parts.index(p) + 1, len(parts), p["title"])
            book = {"id": row["id"], "url": p["url"], "source_url": p["source_url"], "title": p["title"],
                    "author": p["author"] or row.get("author"), "site": row["site"], "chapters": None, "cycle": 0}
            try:
                got.files[p["url"]] = _download_file(cfg, book, download_fn, tmp / f"{p['number']}-{int(second)}")
                got.notes.pop(p["url"], None)
            except RunStopped:
                raise
            except samlib.NoFreeCopy as e:
                got.notes[p["url"]] = f"no free copy: {e}"
            except Exception as e:  # noqa: BLE001 - the other books are still worth having
                log.warning("%s: %s", p["source_url"], e)
                got.notes[p["url"]] = f"failed: {plain(e)}"
                failed.append(p)
        todo = failed
    return got


def _download_cycle(cfg: Config, row: dict, download_fn: Callable, tmp: Path,
                    step: Callable[[int, int, str], None] | None = None) -> Fetched:
    """All books of a cycle that are not here yet. Without its first book the cycle is of no use: then
    nothing else is fetched, and the failure is the cycle's (NoFreeCopy: to the manual list)."""
    parts = cycle_store.missing(row["parts"])
    if not parts:
        raise library.LibraryError(f"'{row['title']}': no book of the cycle is left to download")
    first, count = row["parts"][0], len(parts)
    got = Fetched()
    if parts[0]["url"] == first["url"]:
        if step:
            step(1, count, first["title"])
        book = {**row, "url": first["url"], "source_url": first["source_url"], "title": first["title"],
                "author": first["author"] or row.get("author"), "chapters": None, "cycle": 0}
        try:
            got.files[first["url"]] = _download_file(cfg, book, download_fn, tmp / "first")
        except samlib.NoFreeCopy as e:
            raise samlib.NoFreeCopy(f"book 1 of the cycle, “{first['title']}”: {e}") from e
        parts = parts[1:]
    offset = count - len(parts)
    rest = fetch_parts(cfg, row, parts, download_fn, tmp,
                       step and (lambda at, _, title: step(at + offset, count, title)))
    got.files.update(rest.files)
    got.notes.update(rest.notes)
    if not got.files:   # you had the first book already, and there is no other
        why = "; ".join(got.notes.values())
        raise (samlib.SamlibError if "failed: " in why else samlib.NoFreeCopy)(why)
    return got


def _download_file(cfg: Config, row: dict, download_fn: Callable, tmp: Path,
                   step: Callable[[int, int, str], None] | None = None) -> Path | Fetched:
    """The slow part: fetch the book into `tmp`, or the books of a cycle (see `with_parts`). Touches no
    database, so it may run in a worker thread."""
    if row.get("cycle"):
        return _download_cycle(cfg, row, download_fn, tmp, step)
    host = host_of(row["url"])

    def lncrawl(url: str, out_dir: Path, **kw) -> Path:
        path = download_fn(url, out_dir, **kw)
        engine.check_against_site(path, row.get("chapters"))   # a source that stops early looks complete to lncrawl
        return path

    if host in russian_sources.RU_HOSTS:
        # Only lncrawl's files are counted against the row here (a truncated one makes the Russian
        # side try its other sources): a site's own EPUB or FB2 numbers its chapters its own way
        # (fb2.top's count is pages), and russian_sources checks what it builds from reader pages.
        return russian_sources.download_russian(cfg, row, lncrawl, tmp,
                                                Path(cfg.download.library_dir) / "_cache")
    site = cfg.sites.get(row["site"])
    return lncrawl(fetch_url(row), tmp, rate_limit=site.rate_limit if site else None)


_HOST_SLOTS: dict[str, threading.Lock] = {}


def _host_slot(url: str) -> threading.Lock:
    with _ACTIVE_LOCK:
        return _HOST_SLOTS.setdefault(host_of(url), threading.Lock())


def _download_worker(cfg: Config, row: dict, download_fn: Callable, tmp: Path,
                     aborted: threading.Event, control: RunControl | None = None) -> Path | Fetched:
    """Run `_download_file` in a worker thread and clean up `tmp` if the run aborted. A site is asked
    for one book at a time, however many runs go: a paused run gives up its turn."""
    nid = row["id"]
    slot = _host_slot(row["url"])
    holding = False

    def halted() -> bool:
        return aborted.is_set() or (control is not None and (control.is_paused() or control.is_stopped()))

    def take_turn() -> None:
        nonlocal holding
        while True:
            if (control is not None and not control.wait_if_paused_worker()) or aborted.is_set():
                raise RunStopped()
            if slot.acquire(timeout=0.25):
                if not halted():
                    holding = True
                    return
                slot.release()

    def give_up_turn() -> None:
        nonlocal holding
        if holding:
            holding = False
            slot.release()

    take_turn()
    if control is not None:
        control.mark_download_started(nid)

    def step(at: int, of: int, title: str) -> None:
        """Before each book of a cycle: Pause and Stop work here too."""
        if halted():
            give_up_turn()
            take_turn()
        if control is not None:
            control.set_cycle_progress(nid, at, of, title)

    try:
        return _download_file(cfg, row, download_fn, tmp, step)
    finally:
        give_up_turn()
        if control is not None:
            control.mark_download_finished(nid)
        if aborted.is_set():
            shutil.rmtree(tmp, ignore_errors=True)


def _download(state: State, cfg: Config, row: dict, download_fn: Callable, *, cfgs=()) -> None:
    """Download the novel's EPUB and move it to the inbox."""
    effective_cfgs = cfgs or (cfg,)
    lang = library.book_language(state, row, effective_cfgs)
    tmp = library.inbox_dir(cfg, lang) / f".tmp-{row['id']}"
    try:
        path = _download_file(cfg, with_parts(state, row), download_fn, tmp)
        library.add_to_inbox(state, cfg, row["id"], path, cfgs=effective_cfgs)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def book_lock(state: State, cfg: Config, row: dict, cfgs) -> Path:
    """The run lock a download of this book takes: a book of the Russian source family or in
    Russian takes the Russian one."""
    lang = library.book_language(state, row, cfgs)
    return lock_file(cfg, "ru" if host_of(row["url"]) in russian_sources.RU_HOSTS else lang)


def download_now(state: State, cfg: Config, nid: int, download_fn: Callable = engine.download,
                 lock_path: str | Path | None = None, *, cfgs=()) -> None:
    """'Download now' from the novel detail screen: one book straight to the inbox, without a
    review or a duplicate check. Takes the run lock (RunLocked if a run holds it; nothing is
    recorded for that); a download failure is recorded as an 'error' stage."""
    row = state.get_novel(nid)
    if row is None:
        raise ValueError(f"no novel with id {nid}")
    effective_cfgs = cfgs or (cfg,)
    lock = Path(lock_path) if lock_path else book_lock(state, cfg, row, effective_cfgs)
    _acquire(lock)
    owner = f"download-{uuid.uuid4().hex}"
    try:
        if not state.claim(nid, owner, os.getpid(), _pid_alive):
            raise RunLocked("another run is in progress and has this book")   # one that started just now
        _download(state, cfg, row, download_fn, cfgs=effective_cfgs)
        state.clear_stages(nid, ["error"])   # an earlier failure no longer applies
    except RunLocked:
        raise
    except Exception as e:
        state.set_stage(nid, "error", "hold", f"#{nid} download: {e}")
        raise
    finally:
        state.unclaim(owner)
        _drop(lock)   # not unlink: Windows refuses while another process reads the lock


def download_for_run(state: State, cfg: Config, nid: int, download_fn: Callable = engine.download,
                     *, cfgs=(), wait: float = 2.0) -> None:
    """Download a book that was put back into its run. A run of its language that is going takes
    it into its own download queue; else it is fetched here. Waits while something else holds the
    lock. Returns when the book has its file, or a note why not."""
    asked = None
    while True:
        row = state.get_novel(nid)
        if (row is None or row["state"] != "approved" or row["file_path"] or not row["run_id"]
                or state.get_stage(nid, "manual") or state.get_stage(nid, "error")):
            return
        ctrl = _live_run(row["run_id"], library.book_language(state, row, cfgs or (cfg,)))
        if ctrl is None:
            try:
                download_now(state, cfg, nid, download_fn, cfgs=cfgs)
                return
            except RunLocked:
                pass   # a run of another process, or one that is just starting or ending
            except samlib.NoFreeCopy as e:
                state.clear_stages(nid, ["error"])
                state.set_stage(nid, "manual", "hold", str(e))
                return
        elif ctrl is not asked:
            ctrl.request_download(nid)
            asked = ctrl
        time.sleep(wait)


def spread_copies(items, cfg, decided, load: dict[str, int]):
    """`items` are (candidate, novel id) pairs, best first. A novel found on several sites is
    kept once, from the site that has the fewest books so far (`load`, updated here for every
    novel kept), so downloads spread evenly over the sites. Order is kept."""
    groups: list[list] = []
    for item in items:
        for g in groups:
            if check_duplicate(item[0], [x[0] for x in g], cfg.dedup, decided).kind == "duplicate":
                g.append(item)
                break
        else:
            groups.append([item])
    kept = []
    for g in groups:
        pick = g[0]
        for item in g[1:]:
            if pick_balanced(pick[0], item[0], load, cfg.sites) is item[0]:
                pick = item
        load[host_of(pick[0].url)] = load.get(host_of(pick[0].url), 0) + 1
        kept.append(pick)
    return kept


def interleave_russian(items: list[tuple[Candidate, int | None]],
                       paid_hosts: set[str]) -> list[tuple[Candidate, int | None]]:
    """Order Russian candidates so paid-host books (e.g. author.today) alternate 1:1 with books
    from the other (free) Russian sites, and the free sites round-robin among themselves.
    Per-site order (most-liked / best first) is preserved."""
    paid: list[tuple[Candidate, int | None]] = []
    by_free_host: dict[str, list[tuple[Candidate, int | None]]] = {}
    for item in items:
        host = host_of(item[0].url)
        if host in paid_hosts:
            paid.append(item)
        else:
            by_free_host.setdefault(host, []).append(item)
    free: list[tuple[Candidate, int | None]] = []
    queues = list(by_free_host.values())
    idx = 0
    while queues:
        next_queues = []
        for q in queues:
            free.append(q[idx])
            if idx + 1 < len(q):
                next_queues.append(q)
        queues = next_queues
        idx += 1
    out: list[tuple[Candidate, int | None]] = []
    for i in range(max(len(paid), len(free))):
        if i < len(paid):
            out.append(paid[i])
        if i < len(free):
            out.append(free[i])
    return out


def _accepted(fn: Callable, kwargs: dict) -> dict:
    """The keywords of `kwargs` that `fn` takes (all of them if it has **kwargs)."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return {}
    if any(p.kind is p.VAR_KEYWORD for p in params.values()):
        return kwargs
    return {k: v for k, v in kwargs.items() if k in params}


def _reason_key(row: dict) -> str:
    stage, _, rest = (row.get("reason") or "unknown").partition(": ")
    first = rest.split("; ")[0] if rest else stage
    first = re.sub(r"\d+(\.\d+)?", "N", first)
    return f"{stage}: {first}"[:80]


def run(state: State, cfg: Config, quotas: dict[str, int], reviewer,
        discover_fn: Callable = discovery.discover, sample_fn: Callable = sample_novel,
        download_fn: Callable = engine.download, hcfg=None, lock_path: str | Path | None = None,
        pages: int = 5, limit: int | None = 30, sites: list[str] | None = None,
        search_fn: Callable = lncrawl_search.search_candidates,
        batch_name: str = "", batch_id: int | None = None,
        control: RunControl | None = None, resume_id: int | None = None,
        retry: list[int] | None = None, shared=(),
        on_start: Callable[[int], None] | None = None) -> RunSummary:
    """Every run is a batch: its books are kept together in their own folder of the inbox. Pass
    `batch_name` to name it yourself, or `batch_id` to carry on an earlier run's batch (a top-up). `resume_id` continues a run that ended
    or was interrupted before it had all its books: the same run, folder, sites and numbers.
    `retry`: failed books to try again on top of the numbers. `shared`: the categories whose number is
    only a share of a total: what one of them cannot find, the others look for.
    `on_start`: told the run's id once the run is stored and can be seen and controlled."""
    if resume_id is not None:
        old = state.get_run(resume_id)
        if old is None or not (missing(state, resume_id) or retry):
            raise ValueError(f"run #{resume_id} has nothing left to do")
        quotas = {c: wanted for c, (_, wanted) in state.quota_status(resume_id).items()}
        sites = state.run_sites(resume_id) or None
        batch_id = old["batch_id"]
        # a category taken out of the config since keeps its books; no more are looked for
        quotas = {c: n for c, n in quotas.items() if c in cfg.categories}
        if not quotas:
            raise ValueError(f"none of run #{resume_id}'s categories is in the configuration any more")
    unknown = [c for c in quotas if c not in cfg.categories]
    if unknown:
        raise ValueError(f"unknown categories: {', '.join(unknown)}")
    if batch_id is not None:
        batch = state.get_batch(batch_id)
        if batch is None or batch["language"] != cfg.language:
            raise ValueError(f"batch {batch_id} is not a {cfg.language} batch")
    if retry:
        control = control or RunControl(language=getattr(cfg, "language", "en"), sites=list(sites or []))
        control.request_retry(retry)
    lock = Path(lock_path) if lock_path else lock_file(cfg)
    recover_interrupted(state, cfg, lock)
    mark = _mark_run(lock, resume_id)
    try:
        if len(_marks(lock)) == 1 and _held(lock) is None:
            library.sweep_tmp(cfg)   # nothing else of this language is going, so no temp folder is in use
        return _run(state, cfg, quotas, reviewer, discover_fn, sample_fn, download_fn, hcfg,
                    pages, limit, sites, search_fn, batch_name, batch_id, control, resume_id, shared, on_start, mark)
    finally:
        state.unclaim(mark.name)
        _drop(mark)


def _run(state, cfg, quotas, reviewer, discover_fn, sample_fn, download_fn, hcfg, pages, limit, sites=None,
         search_fn=lncrawl_search.search_candidates, batch_name="", batch_id=None, control=None,
         resume_id=None, shared=(), on_start=None, mark=None):
    if batch_id is None:
        batch_id = library.new_batch(state, cfg, quotas, batch_name)
    if resume_id is not None:
        run_id = resume_id
        state.reopen_run(run_id, batch_id)
    else:
        run_id = state.start_run(quotas, batch_id, sites, shared)
    ctrl = control if control is not None else RunControl(
        language=getattr(cfg, "language", "en"), sites=list(sites or []))
    if not ctrl.sites and sites:
        ctrl.sites = list(sites)
    ctrl.categories = frozenset(cfg.categories)
    ctrl.owner = mark.name
    mark.write_text(f"{os.getpid()} {run_id}")
    register_control(run_id, ctrl)
    try:
        if on_start is not None:
            on_start(run_id)
        return _run_body(state, cfg, quotas, reviewer, discover_fn, sample_fn, download_fn, hcfg,
                         pages, limit, sites, search_fn, batch_id, run_id, ctrl, resume_id is not None)
    finally:
        unregister_control(run_id, ctrl)


def _run_body(state, cfg, quotas, reviewer, discover_fn, sample_fn, download_fn, hcfg, pages, limit,
              sites, search_fn, batch_id, run_id, ctrl: RunControl, resumed=False):
    sm = RunSummary(run_id)
    this_run: set[int] = set()

    def touched(nid: int) -> None:
        """The run took this book up: it is in the run's lists from now on."""
        ctrl.mark_touched(nid)
        state.seen_by_run(nid, run_id)

    todo = [c for c in cfg.categories if c in quotas]   # categories to work through; a changed one comes back
    aimed: dict[str, int] = dict(quotas)   # category -> its number as this run last took it up
    passes: Counter = Counter()          # category -> how many times it was worked through
    attempted: set[int] = set()          # books reviewed in this run: a further pass leaves them alone
    ai = getattr(reviewer, "available", True)   # False without an API key: books are downloaded unreviewed
    sm.no_ai = not ai
    pending_seen: set[int] = set()       # books counted in sm.pending
    spent: set[str] = set()              # categories that gave their missing books to the others
    kept: set[int] = set()               # extras whose category you gave a new number, which includes them
    only = {host_of(h) for h in sites} if sites else None
    index = None
    if cfg.search.enabled:
        path = cfg.lncrawl_index or default_index_path()
        try:
            if not path:
                raise OSError("none found; set lncrawl_index in config.yaml")
            index = SourceIndex.load(path)
        except (OSError, ValueError) as e:
            sm.errors.append(f"search: no lncrawl source index ({e}); mirrors are not filtered")

    # Downloads run in worker threads, one worker per site: different sites download at the same
    # time, one site never gets two at once, and the review of the next candidate goes on meanwhile.
    # The workers only run lncrawl; every database change happens here, on the main thread.
    executors: dict[str, ThreadPoolExecutor] = {}
    inflight: dict[Future, tuple[int, str, dict, Path]] = {}   # future -> novel id, category, row, tmp dir
    inflight_by_cat: Counter = Counter()
    held: list[tuple[str, Candidate, int]] = []   # skipped for now: their site's download queue is full
    aborted = threading.Event()
    health = SiteHealth()
    # a site that is switched off is as good as gone, also for the books stored from it earlier
    switched_off = {host_of(h) for h in cfg.off_sites}
    health.dead.update({h: "it is switched off in the configuration" for h in switched_off})
    later: list[tuple[str, Candidate, int]] = []   # to try (again) at the end: failed books, sites left alone
    retried: set[int] = set()                      # failed once in this run and put on `later`
    extras: dict[int, str] = {}                     # failed books you asked for again -> category; above the quota
    looked_for: set[int] = set()                   # books of dead sites that were looked for elsewhere
    passed_over: dict[str, set[int]] = {}          # given-up site -> its books this run did not try
    memos: dict[str, discovery.Memo] = {}   # per site: pages fetched so far and the pacing clock, for the whole run
    ru_manual_mode = getattr(cfg, "language", "en") == "ru"
    manual_by_cat: Counter = Counter()
    manual_by_host: Counter = Counter()   # no free copy, per site, in this run ...
    files_by_host: Counter = Counter()    # ... against the files the site did deliver

    def take(nid: int) -> bool:
        """Claim a book: runs that go side by side never work on the same one."""
        return state.claim(nid, ctrl.owner, os.getpid(), _pid_alive)

    def leave(nid: int) -> None:
        state.unclaim(ctrl.owner, nid)

    def event(text: str, level: int = logging.INFO) -> None:
        """Something that happened: shown on the dashboard and written to the log."""
        ctrl.add_event(text)
        log.log(level, "run #%s: %s", run_id, text)

    def site_changed(decision: str) -> None:
        ctrl.set_problems({**{h: f"left alone for now: {why}" for h, why in health.paused.items()},
                           **{h: f"not used any more in this run: {why}" for h, why in health.dead.items() if h not in switched_off}})
        if decision:
            event(decision, logging.WARNING)

    def site_ok(host: str) -> None:
        was_paused = host in health.paused
        health.ok(host)
        if was_paused:
            site_changed(f"{host} works again")

    def sample(url: str, **kw):
        """The sampler, noting whether the site answers."""
        host = host_of(url)
        try:
            out = sample_fn(url, **kw)
        except russian_sources.PermanentSampleError:
            raise
        except Exception as e:
            site_changed(health.failed(host, e))
            raise
        site_ok(host)
        return out

    def cycle_sampler(parts: list[dict]):
        """A cycle is judged by the chapters of its first book; when those can never be read (it is
        paid through and through), by the next one's."""
        def run(_url: str, **kw):
            for i, p in enumerate(parts[:3]):
                try:
                    return sample(p["source_url"], **kw)
                except russian_sources.PermanentSampleError:
                    if i == len(parts[:3]) - 1:
                        raise
        return run

    def try_later(cat: str, c: Candidate, nid: int) -> None:
        if not any(x[2] == nid for x in later):
            later.append((cat, c, nid))

    def failed_once(cat: str, c: Candidate, nid: int) -> None:
        """A book that failed gets one more try at the end of the run."""
        if nid not in retried and not _error_exhausted(state, nid):
            retried.add(nid)
            try_later(cat, c, nid)

    def site_ready(cat: str, c: Candidate, nid: int) -> bool:
        """False when the book's site is left alone: the book then waits, or is left to a later run."""
        host = host_of(c.url)
        if host in health.dead:
            if not redirected(cat, nid):
                passed_over.setdefault(host, set()).add(nid)
            return False
        if health.wait_left(host) > 0:
            try_later(cat, c, nid)
            return False
        return True

    def redirected(cat: str, nid: int) -> bool:
        """An accepted book of a site that is gone: look for it on the other sites, once per run, and
        put it back in line from there."""
        row = state.get_novel(nid)
        if row is None or row["state"] != "approved" or nid in looked_for or ru_manual_mode or not take(nid):
            return False
        looked_for.add(nid)
        ctrl.set_activity(f"Looking for \u201c{row['title']}\u201d on another site\u2026", category=cat)
        ok, what = redirect.redirect(state, cfg, row, skip=set(health.dead) | set(health.paused), only=only)
        event(what)
        if ok:
            later[:] = [x for x in later if x[2] != nid]
            try_later(cat, Candidate.from_row(state.get_novel(nid)), nid)
        return ok

    def quota(cat: str) -> tuple[int, int]:
        """(got, wanted) as it is now; (0, 0) for a category taken out of the run."""
        return state.quota_status(run_id).get(cat, (0, 0))

    def take_edits() -> None:
        """You changed numbers: work through those categories (again), if they lack books."""
        for cat in ctrl.take_edits():
            got, wanted = quota(cat)
            for nid in [n for n, c in extras.items() if c == cat]:
                if wanted:
                    kept.add(nid)
                else:
                    del extras[nid]
            if not wanted and cat in todo:
                todo.remove(cat)
            # one still in line, or only lowered, needs no further pass
            if wanted > max(got, aimed.get(cat, 0)) and cat not in todo and cat in cfg.categories:
                todo.append(cat)
            if wanted > aimed.get(cat, 0):
                spent.discard(cat)
            aimed[cat] = wanted

    def pass_on_shares() -> bool:
        """What a category without a number of its own could not find, the others of its kind look
        for, so that the total is reached. True when one of them has more to do."""
        shared, status = state.shared_categories(run_id) & set(cfg.categories), state.quota_status(run_id)
        lacks = {c: status[c][1] - status[c][0] - sm.pending.get(c, 0) for c in shared}
        lacks = {c: n for c, n in lacks.items() if n > 0}
        takers = {c: status[c][1] for c in cfg.categories if c in shared and c not in lacks and c not in spent}
        if not lacks or not takers:
            return False
        spent.update(lacks)
        gets = {c: n - takers[c] for c, n in spread(sum(lacks.values()), takers).items() if n > takers[c]}
        state.move_shares(run_id, {**{c: -n for c, n in lacks.items()}, **gets})
        for cat, n in gets.items():
            aimed[cat] = takers[cat] + n
            todo.append(cat)
        event(f"no more books found for {', '.join(lacks)}: "
              + ", ".join(f"{n} more {c}" for c, n in gets.items()) + " instead")
        return True

    def add_pending(cat: str, nid: int) -> None:
        if nid not in pending_seen:   # it may fit several categories, or come up in a further pass
            pending_seen.add(nid)
            sm.pending[cat] = sm.pending.get(cat, 0) + 1

    def checkpoint() -> None:
        ctrl.checkpoint(state, run_id, on_pause_wait=lambda: harvest(wait=False))

    def is_paid_host(host: str) -> bool:
        if not ru_manual_mode or host not in PAID_HOSTS:
            return False
        site = cfg.sites.get(host)
        return not (site and site.free_only)

    paid_hosts_set = {host_of(h) for h in PAID_HOSTS if is_paid_host(host_of(h))}

    def manual_slots_full(cat: str, nid: int | None = None) -> bool:
        """Manual books of `cat`, with the paid ones still on their way, fill its cap. A held book
        counts only those held before it, never itself."""
        harvest()
        _, wanted = quota(cat)
        inflight_paid = sum(1 for v in inflight.values()
                            if v[1] == cat and may_go_manual(host_of(v[2]["url"]), cat))
        ids = [h[2] for h in held]
        ahead = held[:ids.index(nid)] if nid in ids else held
        waiting_paid = sum(1 for hcat, _, hid in ahead
                           if hcat == cat
                           and (r := state.get_novel(hid)) is not None
                           and r["state"] == "approved"
                           and is_paid_host(host_of(r["url"])))
        return manual_by_cat[cat] + inflight_paid + waiting_paid >= wanted

    def cap_reached(cat: str) -> bool:
        """The manual list really has its share of `cat`, whatever is still downloading."""
        return manual_by_cat[cat] >= quota(cat)[1]

    def may_go_manual(host: str, cat: str) -> bool:
        """Sites the manual cap of `cat` holds back: the paid ones, and a free one that had no copy
        more often than it gave a file, a quota's worth of times (running downloads included)."""
        if is_paid_host(host):
            return True
        missed = manual_by_host[host]
        if missed <= files_by_host[host]:
            return False
        running = sum(1 for v in inflight.values() if host_of(v[2]["url"]) == host)
        return missed + running >= quota(cat)[1]

    def manual_room(cat: str, url: str, nid: int | None = None) -> bool:
        """False when the book at `url` must be passed over because `cat`'s manual cap is full. A
        cap that is full only on paper (a paid download may still arrive as a file) is waited out,
        so that no candidate is dropped for good on a guess."""
        if not ru_manual_mode:
            return True
        harvest()
        if not may_go_manual(host_of(url), cat):
            return True
        while manual_slots_full(cat, nid):
            running = [f for f, v in inflight.items()
                       if v[1] == cat and may_go_manual(host_of(v[2]["url"]), cat)]
            if cap_reached(cat) or not running:
                return False
            checkpoint()
            wait_futures(running, timeout=0.25, return_when=FIRST_COMPLETED)
        return True

    def site_full(row: dict) -> bool:
        """Too many chapters already wait on this book's site. A book is always allowed on an idle
        site, and the limit is in chapters because the waiting time is chapters / the site's speed."""
        cap = cfg.download.max_queued_chapters_per_site
        host = host_of(row["url"])
        queued = sum(v[2].get("chapters") or UNKNOWN_CHAPTERS
                     for v in inflight.values() if host_of(v[2]["url"]) == host)
        return bool(cap) and queued > 0 and queued + (row.get("chapters") or UNKNOWN_CHAPTERS) > cap

    def hold(row: dict, cat: str, c: Candidate | None = None) -> None:
        if not any(h[2] == row["id"] for h in held):
            held.append((cat, c or Candidate.from_row(row), row["id"]))

    def wait_one() -> None:
        """Block until one running download is done, and file it."""
        ctrl.set_activity(f"Waiting for active downloads ({len(inflight)} in flight)\u2026")
        while inflight:
            checkpoint()
            done, _ = wait_futures(list(inflight), timeout=0.25, return_when=FIRST_COMPLETED)
            harvest()
            if done:
                return
        harvest()

    def needs(cat):
        # books waiting for their Opus answer, or still downloading, count as expected, or a big
        # job would review (and pay for) far more candidates than it needs
        harvest()
        got, wanted = quota(cat)
        return got + sm.pending.get(cat, 0) + inflight_by_cat[cat] < wanted

    def wants_more(cat):
        """Whether to review one more candidate for `cat`. Books that are already approved and only
        held back because their site is busy count as on their way: they will be downloaded, so
        no new book is reviewed (and paid for) in their place."""
        if not needs(cat):
            return False
        got, wanted = quota(cat)
        waiting = sum(1 for hcat, _, hid in held
                      if hcat == cat and (state.get_novel(hid) or {}).get("state") == "approved")
        return got + sm.pending.get(cat, 0) + inflight_by_cat[cat] + waiting < wanted

    gave_up: set[int] = set()   # batch failed for good: not reviewed again before the next run

    def mine(nid: int) -> bool:
        """A novel of this run's language (batches of the other language are left to its run)."""
        row = state.get_novel(nid)
        return row is not None and library.book_language(state, row, [cfg]) == getattr(cfg, "language", "en")

    def ours(row: dict) -> bool:
        """A stored book this run may take up: of its language, and of its sites when the run is
        limited to some. (Held books and the approved ones `consider` meets come from these lists or
        from this run's own discovery, so this is the one place stored books are filtered.)"""
        return (library.book_language(state, row, [cfg]) == getattr(cfg, "language", "en")
                and (only is None or host_of(row["url"]) in only))

    def collect_batches():
        """Apply the Opus answers of finished batches (the previous runs' borderline novels)."""
        if not ai:
            return
        in_flight = state.batches_in_flight()
        if in_flight:
            ctrl.set_activity("Checking finished second-opinion batches\u2026")
        for bid in in_flight:
            checkpoint()
            if not all(mine(n) for n in state.pending_in_batch(bid)):
                continue                       # another language's batch: its own run applies it
            if not all(take(n) for n in state.pending_in_batch(bid)):
                continue                       # another run that is going applies it
            try:
                answers = reviewer.collect_batch(bid)
            except (AIFatal, RunStopped):
                raise
            except Exception as e:  # noqa: BLE001 - try again at the next run
                sm.errors.append(f"batch {bid}: {e}")
                answers = None
            if answers is None:                # still running, or it could not be asked
                for n in state.pending_in_batch(bid):
                    leave(n)                   # whichever run asks next applies it
                continue
            waiting = state.pending_in_batch(bid)
            for nid in waiting:
                touched(nid)
                if apply_batch_answer(state, nid, answers.get(nid, "missing from the batch results")) == "dropped":
                    gave_up.add(nid)

    def submit_batches():
        """Send the borderline novels queued in this run (and earlier failures) to Opus."""
        if not ai:
            return
        waiting = [(n, p) for n, p in state.pending_unsubmitted().items() if mine(n) and take(n)]
        if waiting:
            ctrl.set_activity(f"Submitting {len(waiting)} borderline book(s) for batch review\u2026")
        for i in range(0, len(waiting), BATCH_SIZE):
            checkpoint()
            chunk = dict(waiting[i:i + BATCH_SIZE])
            try:
                bid = reviewer.submit_batch(chunk)
            except (AIFatal, RunStopped):
                raise
            except Exception as e:  # noqa: BLE001 - they stay queued for the next run
                sm.errors.append(f"batch submit: {e}")
                return
            state.set_batch(list(chunk), bid)

    def err(nid, stage, e, *, permanent: bool = False):
        msg = f"#{nid} {stage}: {e}"
        sm.errors.append(msg)
        prev = state.get_stage(nid, "error")
        prev_attempts = (prev["data"].get("attempts", 1) if prev else 0)
        attempts = MAX_ERROR_ATTEMPTS if permanent else prev_attempts + 1
        data = {"attempts": attempts, "stage": stage, **({"permanent": True} if permanent else {})}
        state.set_stage(nid, "error", "hold", msg, data)
        title = (state.get_novel(nid) or {}).get("title", f"#{nid}")
        event(f"\u201c{title}\u201d: the {stage} failed: {plain(e)}", logging.WARNING)
        log.warning("run #%s: #%s %s, attempt %s, in full: %s", run_id, nid, stage, attempts, e,
                    exc_info=None if isinstance(e, engine.EngineError) else e)

    def finish_download(fut: Future) -> None:
        """A worker is done: file the book in the inbox (or record why not). Main thread only."""
        nid = inflight[fut][0]
        try:
            file_download(fut)
        finally:
            ctrl.set_on_way(nid, None)   # only now: until it is counted, it is on its way

    def file_download(fut: Future) -> None:
        nid, cat, row, tmp = inflight.pop(fut)
        inflight_by_cat[cat] -= 1
        ctrl.mark_download_finished(nid)
        try:
            try:
                path = fut.result()
                library.add_to_inbox(state, cfg, nid, path)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        except RunStopped:
            return
        except samlib.NoFreeCopy as e:
            state.set_stage(nid, "manual", "hold", str(e))
            if cat is None:
                pass   # it counts for its own run once you have added the file
            elif ru_manual_mode:
                # Russian runs match manual books with automatically downloaded books: a manual
                # book counts toward this category's manual cap, not toward the download quota.
                manual_by_cat[cat] += 1
                manual_by_host[host_of(row["url"])] += 1
            else:
                state.add_to_quota(run_id, cat)
            sm.manual.append(row["title"])
            event(f"\u201c{row['title']}\u201d: no free copy found, it is on the manual list")
            return
        except (zipfile.BadZipFile, library.LibraryError) as e:
            err(nid, "download", e, permanent=True)
            return
        except Exception as e:  # noqa: BLE001 - one bad novel must not stop the run
            err(nid, "download", e)
            host = host_of(row["url"])
            # a Russian book's file comes from other sites than its own
            if host not in russian_sources.RU_HOSTS and not is_book_problem(e):
                site_changed(health.failed(host, e))
            if cat is not None:
                failed_once(cat, Candidate.from_row(row), nid)
            return
        if row["cycle"]:
            lacks = len(cycle_store.missing(state.cycle_parts(nid)))
            event(f"\u201c{row['title']}\u201d: {len(path.files)} books of the cycle downloaded"
                  + (f", {lacks} not found: they are on the manual list" if lacks else ""))
        else:
            event(f"\u201c{row['title']}\u201d downloaded")
        site_ok(host_of(row["url"]))
        state.clear_stages(nid, ["error"])   # an earlier failure no longer applies
        files_by_host[host_of(row["url"])] += 1
        # one put back into a run (no category) was counted for that run by add_to_inbox
        if cat is not None and not (state.get_novel(nid) or {}).get("run_id"):
            state.add_to_quota(run_id, cat)
        sm.downloaded.append(row["title"])

    def harvest(wait: bool = False, until_edit: bool = False) -> None:
        """File every finished download; with `wait`, first wait for all that are still running
        (with `until_edit`, only until you change the run's numbers).
        Books put back into a run are queued here first."""
        while True:
            take_downloads()
            running = list(inflight)
            if wait and running and not any(f.done() for f in running):
                ctrl.set_activity(f"Waiting for remaining downloads ({len(running)} in flight)\u2026")
                while running and not any(f.done() for f in running):
                    if until_edit and ctrl.edited():
                        return
                    checkpoint()
                    wait_futures(running, timeout=0.25, return_when=FIRST_COMPLETED)
                    running = list(inflight)
            finished = [f for f in running if f.done()]
            for fut in finished:
                finish_download(fut)
            if not wait or not inflight or (until_edit and ctrl.edited()):
                return

    def fetch(nid, cat):
        """Stage 6 for an approved novel: re-check duplicates, then start its download."""
        if any(v[0] == nid for v in inflight.values()):
            return   # already downloading
        if state.get_stage(nid, "manual") or _error_exhausted(state, nid):
            return   # manual list, or permanent/exhausted error: not retried automatically
        if not take(nid):
            return
        touched(nid)
        state.assign_batch(nid, batch_id)   # a book found by an earlier run keeps that run's batch
        row = state.get_novel(nid)
        cand = Candidate.from_row(row)
        # a copy of this novel from another site may still be downloading: it counts as taken
        with _ACTIVE_LOCK:
            beside = [c for c in _ACTIVE_RUNS.values() if c is not ctrl]
        coming = {v[0] for v in inflight.values()}
        for seen in (c.snapshot() for c in beside):   # what the other runs are downloading is taken too
            coming |= seen["queued_downloads"] | seen["active_downloads"]
        taken, owner = cycle_store.known_copies(
            state, row, state.novels_in_states(_TAKEN)
            + [r for r in map(state.get_novel, coming - {nid}) if r is not None])
        v = check_duplicate(cand, taken, cfg.dedup, state.decided_pairs())
        if v.kind != "new":
            other = owner[normalize_url(v.match.url)]
            if v.kind == "duplicate":
                state.set_stage(nid, "dedup", "reject", v.reason)
                state.set_state(nid, "rejected", f"duplicate of #{other['id']}: {v.reason}")
                sm.duplicates += 1
            else:
                state.link_duplicates(nid, other["id"], "possible", v.score)
                state.set_stage(nid, "dedup", "hold", f"possible duplicate of #{other['id']}")
                sm.held += 1
            return
        start_download(nid, cat, row)

    def take_downloads() -> None:
        """Queue the books put back into a run: no review and no duplicate check, you asked for them."""
        if ctrl.is_stopped():
            return
        for nid in ctrl.take_downloads():
            row = state.get_novel(nid)
            if (row and row["run_id"] and row["state"] == "approved" and not row["file_path"]
                    and not any(v[0] == nid for v in inflight.values())):
                touched(nid)
                start_download(nid, None, row)

    def start_download(nid: int, cat: str | None, row: dict) -> None:
        """Queue the download on the book's site. `cat` is None for a book that was put back into
        a run: it takes no place of this run's categories."""
        if not take(nid):
            return
        try:
            tmp = library.inbox_dir(cfg) / f".tmp-{run_id}-{nid}"      # this run's language
            host = host_of(row["url"])
            if host not in executors:
                executors[host] = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"download-{host}")
            ctrl.mark_download_queued(nid)
            fut = executors[host].submit(_download_worker, cfg, with_parts(state, row), download_fn, tmp, aborted, ctrl)
        except Exception as e:  # noqa: BLE001 - one bad novel must not stop the run
            ctrl.mark_download_finished(nid)
            err(nid, "download", e)
            return
        event(f"\u201c{row['title']}\u201d: download queued from {host}")
        inflight[fut] = (nid, cat, row, tmp)
        inflight_by_cat[cat] += 1
        ctrl.set_on_way(nid, cat)

    def when_reachable(review: Callable[[], str], cat: str) -> str:
        """`review`, tried again while the Anthropic API cannot be reached, or is overloaded or limits
        our requests: that is no fault of the book, and the next one would fail the same way. Downloads
        go on being filed meanwhile."""
        for wait in _API_WAITS:
            try:
                return review()
            except _API_DOWN as e:
                down = isinstance(e, anthropic.APIConnectionError)
                what = "No connection to the Anthropic API" if down else "The Anthropic API is busy or out of order"
                event(f"{what[0].lower()}{what[1:]}, trying again in {wait} s: {e}", logging.WARNING)
                ctrl.set_activity(f"{what}; trying again at "
                                  f"{time.strftime('%H:%M:%S', time.localtime(time.time() + wait))}\u2026",
                                  category=cat)
                for _ in range(wait * 4):
                    checkpoint()   # Pause and Stop work during the wait
                    harvest()
                    _pause(0.25)
        try:
            return review()
        except _API_DOWN as e:
            raise AIFatal(f"the Anthropic API could not be reached ({e})") from e

    def consider(c: Candidate, cat: str, nid: int | None = None):
        checkpoint()
        nid = nid or adding.store(state, c)
        row = state.get_novel(nid)
        if row["state"] in _DONE or _error_exhausted(state, nid):
            return
        if not site_ready(cat, c, nid):
            return
        if not take(nid):
            return
        if row["state"] == "approved":
            if row["run_id"]:
                if not row["file_path"]:
                    ctrl.request_download(nid)
            elif not row["file_path"] and not state.get_stage(nid, "manual") and not _error_exhausted(state, nid):
                if site_full(row):
                    leave(nid)
                    hold(row, cat, c)
                else:
                    fetch(nid, cat)
            return
        if nid in gave_up:
            return
        state.assign_batch(nid, batch_id)   # the batch of the run that first looked at the book
        if state.is_pending(nid):
            if not ai:
                return   # its answer cannot be fetched now: leave it, and look for another book
            touched(nid)
            add_pending(cat, nid)   # its answer comes with a batch
            return
        cands = matching_categories(Candidate.from_row(row), cfg)
        if cands and cat not in cands:
            leave(nid)
            return  # belongs to another category; considered when that one is processed
        if ru_manual_mode and not row["cycle"]:
            ctrl.set_activity(f"Looking whether \u201c{row['title']}\u201d is part of a cycle\u2026", category=cat)
            try:
                cycle = cycle_store.group(state, cfg, row)
            except Exception as e:  # noqa: BLE001 - it must not be judged alone by mistake: tried again
                touched(nid)
                err(nid, "cycle lookup", e)
                failed_once(cat, c, nid)
                return
            if cycle is not None:
                event(f"\u201c{row['title']}\u201d is part of the cycle \u201c{cycle['title']}\u201d "
                      f"({cycle['cycle']} books), which is accepted or rejected as a whole")
                if nid in extras:   # the place you asked for goes to the cycle
                    extras[cycle["id"]] = extras.pop(nid)
                if cycle["state"] == "rejected":
                    touched(cycle["id"])
                consider(Candidate.from_row(cycle), cat, cycle["id"])
                return
        if site_full(row):
            leave(nid)
            hold(row, cat, c)   # not reviewed yet: a slow site must not fill the whole quota
            return
        # stage 1 duplicate check, before any AI money is spent
        touched(nid)
        me = Candidate.from_row(row)
        known, owner = cycle_store.known_copies(state, row, state.known_for_dedup(nid))
        v = check_duplicate(me, known, cfg.dedup, state.decided_pairs())
        if v.kind == "duplicate":
            other = owner[normalize_url(v.match.url)]
            if (other["cycle"] == row["cycle"] == 0 and other["id"] in this_run and other["state"] == "candidate"
                    and pick_preferred(me, v.match, cfg.sites) is me):
                state.set_stage(other["id"], "dedup", "reject", f"better copy #{nid}")
                state.set_state(other["id"], "rejected", f"duplicate of #{nid}: preferred site")
            else:
                state.set_stage(nid, "dedup", "reject", v.reason)
                state.set_state(nid, "rejected", f"duplicate of #{other['id']}: {v.reason}")
                sm.duplicates += 1
                return
        elif v.kind == "uncertain":
            other = owner[normalize_url(v.match.url)]
            if other["state"] != "rejected":  # a mere look-alike of a rejected book is not worth asking about
                state.link_duplicates(nid, other["id"], "possible", v.score)
                state.set_stage(nid, "dedup", "hold", f"possible duplicate of #{other['id']}: {v.reason}")
                sm.held += 1
                return
        this_run.add(nid)
        attempted.add(nid)

        def on_stage(stage_label: str) -> None:
            checkpoint()
            ctrl.set_activity(
                f"Reviewing \u201c{row['title']}\u201d \u2014 {stage_label}",
                category=cat,
                book_id=nid,
                book_title=row["title"],
                book_stage=stage_label,
            )

        try:
            sampler = cycle_sampler(state.cycle_parts(nid)) if row["cycle"] else sample
            out = when_reachable(lambda: review_novel(state, nid, cat, cfg, reviewer, sampler, hcfg,
                                                      defer=cfg.review.use_batches, on_stage=on_stage), cat)
        except (AIFatal, RunStopped):
            raise
        except russian_sources.PermanentSampleError as e:
            err(nid, "review", e, permanent=True)
            return
        except Exception as e:  # noqa: BLE001 - one bad novel must not stop the run
            err(nid, "review", e)
            failed_once(cat, c, nid)
            return
        finally:
            ctrl.clear_current_book()
        if out in ("rejected", "approved", "pending"):
            state.clear_stages(nid, ["error"])
        reason = (state.get_novel(nid)["reason"] or "")[:160]
        event(f"\u201c{row['title']}\u201d: {out}" + (f" \u2014 {reason}" if reason else ""))
        if out == "rejected":
            sm.rejections.setdefault(cat, Counter())[_reason_key(state.get_novel(nid))] += 1
        elif out == "approved":
            if nid in extras or needs(cat):
                fetch(nid, cat)
            else:   # you lowered or removed the category during the review
                leave(nid)
                event(f"\u201c{row['title']}\u201d is kept for a later run: {cat} needs no more books in this one")
        elif out == "pending":
            add_pending(cat, nid)
        else:
            sm.held += 1

    def wait_for_capacity(cat: str) -> bool:
        """True when `cat` can take another candidate. In Russian mode, in-flight downloads may
        land on the manual list instead of filling the download quota, so while
        `got + pending < wanted` we drain freed `held` items for `cat` and wait for an in-flight
        download of `cat` rather than ending the category early."""
        if wants_more(cat):
            return True
        if not ru_manual_mode:
            return False
        while not wants_more(cat):
            checkpoint()
            got, wanted = quota(cat)
            if got + sm.pending.get(cat, 0) >= wanted:
                return False
            progressed = False
            for item in list(held):
                checkpoint()
                hcat, hc, hid = item
                if hcat != cat:
                    continue
                r = state.get_novel(hid)
                if r is None or not manual_room(hcat, r["url"], hid) or not needs(hcat):
                    held.remove(item)
                    progressed = True
                    continue
                if not site_full(r):
                    held.remove(item)
                    progressed = True
                    try:
                        consider(hc, hcat, hid)
                    except (AIFatal, RunStopped):
                        raise
                    except Exception as e:  # noqa: BLE001 - one bad novel must not stop the run
                        sm.errors.append(f"{hc.url}: {e}")
            if progressed:
                continue
            cat_inflight = [f for f, v in inflight.items() if v[1] == cat]
            if not cat_inflight:
                return wants_more(cat)
            ctrl.set_activity(f"Waiting for {cat} downloads ({len(cat_inflight)} in flight)\u2026",
                              category=cat)
            while cat_inflight and not any(f.done() for f in cat_inflight):
                checkpoint()
                wait_futures(cat_inflight, timeout=0.25, return_when=FIRST_COMPLETED)
                cat_inflight = [f for f, v in inflight.items() if v[1] == cat]
            harvest()
        return True

    skipped = [0]
    means = state.site_means()   # each site's own mean rating, for ordering candidates

    def skip(url: str) -> bool:
        """Decided novels need neither a page fetch nor a review. Discovery calls this between its
        page fetches, so it is also where finished downloads get filed during a long listing."""
        checkpoint()
        harvest()
        row = state.find_by_url(normalize_url(url))
        if row is None or row["state"] == "candidate":   # a book of a known cycle is decided on with it
            row = state.cycle_of([normalize_url(url)]) or row
        done = row is not None and (row["state"] in _DONE or _error_exhausted(state, row["id"]))
        skipped[0] += done
        return done

    def drop_downloads() -> None:
        """Give up the downloads that are not filed: nothing new starts, no temp folder stays."""
        aborted.set()
        for ex in executors.values():
            ex.shutdown(wait=False, cancel_futures=True)
        for nid, _, _, tmp in list(inflight.values()):
            ctrl.mark_download_finished(nid)
            shutil.rmtree(tmp, ignore_errors=True)

    def elsewhere(row: dict) -> dict:
        """A failed book you asked for again: its site did not give it, so it is looked for on your
        other sites first, once per run, and tried from there. The book as it is to be tried: from
        its own site again when no other has it."""
        nid = row["id"]
        if row["cycle"] or nid in looked_for or not take(nid):   # a cycle is not one book that another site lists
            return row
        looked_for.add(nid)
        ctrl.set_activity(f"Looking for \u201c{row['title']}\u201d on another site\u2026")
        try:
            ok, what = redirect.redirect(state, cfg, row, skip=set(health.dead) | set(health.paused), only=only)
        except Exception as e:  # noqa: BLE001 - the look failed, the book is still tried
            ok, what = False, f"\u201c{row['title']}\u201d: looking on the other sites failed: {plain(e)}"
        event(what if ok else f"{what}; trying {row['site']} again")
        return state.get_novel(nid) if ok else row

    def take_retries() -> None:
        """Put the failed books you asked for back in line, each with a place of its own."""
        taken = 0
        for nid in ctrl.take_retries():
            row = state.get_novel(nid)
            if (row is None or row["state"] not in ("candidate", "approved") or nid in extras
                    or _error_exhausted(state, nid)):   # replaced since you asked
                continue
            c = Candidate.from_row(row)
            wants = state.quota_status(run_id)
            cat = next((k for k in cfg.categories if k in wants and k in matching_categories(c, cfg)), None)
            if cat is None:
                continue
            checkpoint()
            extras[nid] = cat
            state.raise_quota(run_id, cat)
            try_later(cat, Candidate.from_row(elsewhere(row)), nid)
            taken += 1
        if taken:
            event(f"trying {taken} failed book{'s' if taken > 1 else ''} again")

    def settle_extras() -> None:
        """The places of the asked-for books that were not accepted after all are given back."""
        for nid, cat in extras.items():
            if nid in kept:
                continue
            row = state.get_novel(nid) or {}
            elsewhere = row.get("run_id") not in (None, run_id)   # it counts for another run
            if elsewhere or (row.get("state") not in _TAKEN and not state.is_pending(nid)):
                state.raise_quota(run_id, cat, -1)
        extras.clear()
        kept.clear()

    def finish_stopped() -> RunSummary:
        """The user pressed Stop: file what has arrived, drop the rest, close the run."""
        harvest()   # before `aborted` is set: from then on a worker deletes the file it just fetched
        drop_downloads()
        settle_extras()
        sm.quotas = state.quota_status(run_id)
        sm.usage = getattr(reviewer, "usage_text", lambda: "")()
        summary = sm.text()
        summary = (summary + "\nstopped by user") if summary else "stopped by user"
        state.finish_run(run_id, "stopped", summary)
        return sm

    def finish_failed(e: BaseException) -> None:
        drop_downloads()
        log.error("run #%s failed", run_id, exc_info=e)
        state.finish_run(run_id, "failed", f"error: {e!r}")

    def drain_held() -> None:
        """Books skipped because their site was busy: take them as room frees up."""
        while held and not ctrl.edited():
            checkpoint()
            progress = False
            for item in list(held):
                checkpoint()
                hcat, hc, hid = item
                r = state.get_novel(hid)
                if r is None or not manual_room(hcat, r["url"], hid) or (hid not in extras and not needs(hcat)):
                    held.remove(item)
                elif not site_full(r):
                    held.remove(item)
                    progress = True
                    try:
                        consider(hc, hcat, hid)
                    except (AIFatal, RunStopped):
                        raise
                    except Exception as e:  # noqa: BLE001 - one bad novel must not stop the run
                        sm.errors.append(f"{hc.url}: {e}")
            if held and not progress:
                if not inflight:
                    return
                wait_one()

    def drain_later() -> None:
        """The second try of the books that failed, and the books of sites that were left alone."""
        while later and not ctrl.edited():
            checkpoint()
            harvest()
            progress = False
            for item in list(later):
                checkpoint()
                lcat, lc, lid = item
                r = state.get_novel(lid)
                host = host_of(lc.url)
                if r is None or r["state"] in _DONE or _error_exhausted(state, lid):
                    later.remove(item)
                elif host in health.dead:
                    later.remove(item)
                    if redirected(lcat, lid):
                        progress = True
                    else:
                        passed_over.setdefault(host, set()).add(lid)
                elif lid not in extras and not needs(lcat):
                    if not inflight_by_cat[lcat]:   # else a download may still fail and leave room
                        later.remove(item)
                elif not manual_room(lcat, lc.url, lid):
                    later.remove(item)
                elif health.wait_left(host) <= 0 and not site_full(r):
                    later.remove(item)
                    progress = True
                    event(f"Trying \u201c{r['title']}\u201d" + (" again" if lid in retried else ""))
                    try:
                        consider(lc, lcat, lid)
                    except (AIFatal, RunStopped):
                        raise
                    except Exception as e:  # noqa: BLE001 - one bad novel must not stop the run
                        sm.errors.append(f"{lc.url}: {e}")
            drain_held()
            if not later or progress:
                continue
            if inflight:
                wait_one()
                continue
            host, left = min(((h, health.wait_left(h)) for h in {host_of(x[1].url) for x in later}),
                             key=lambda x: x[1])
            if left > 0:
                ctrl.set_activity(f"Everything else is done; waiting to try {host} again at "
                                  f"{time.strftime('%H:%M', time.localtime(time.time() + left))}\u2026")
                _pause(min(left, 0.25))

    def work_through(cat: str) -> None:
        """Find the books `cat` still lacks: the approved ones first, then the sites' lists."""
        passes[cat] += 1
        checkpoint()
        ctrl.set_activity(f"Checking approved books for {cat}\u2026", category=cat)
        # approved earlier but never downloaded: no new review
        for r in state.all_novels("approved"):
            checkpoint()
            if (not r["file_path"] and not r["run_id"] and ours(r)
                    and r["id"] not in retried   # its second try comes at the end
                    and not state.get_stage(r["id"], "manual")
                    and not _error_exhausted(state, r["id"])
                    and cat in matching_categories(Candidate.from_row(r), cfg)):
                if not wait_for_capacity(cat):
                    break
                if not manual_room(cat, r["url"], r["id"]):
                    continue
                if not wait_for_capacity(cat):   # the wait above may have filled the quota
                    break
                if not site_ready(cat, Candidate.from_row(r), r["id"]):
                    continue
                if site_full(r):
                    hold(r, cat)
                else:
                    fetch(r["id"], cat)
        if not wait_for_capacity(cat):
            return

        def best(c: Candidate) -> float:
            if c.rating is None or c.votes is None:
                return -1.0
            return bayesian_rating(c.rating, c.votes, c.rating_scale,
                                   means.get(c.site, cfg.filters.default_site_mean),
                                   cfg.filters.vote_prior)

        for page in range(1, pages * passes[cat] + 1):   # a further pass looks deeper
            checkpoint()
            # url -> (candidate, novel id if it is already stored); a freshly discovered
            # copy replaces the stored one, which refreshes its metadata
            found: dict[str, tuple[Candidate, int | None]] = {}
            if page == 1:  # queued with `add`, discovered earlier but never reviewed, re-reviews
                for r in state.all_novels("candidate"):
                    c = Candidate.from_row(r)
                    if ours(r) and cat in matching_categories(c, cfg):
                        found[c.url] = (c, r["id"])
            listed, skipped_before = 0, skipped[0]
            for host, site in cfg.sites.items():
                checkpoint()
                if not site.adapter or (only is not None and host_of(host) not in only):
                    continue
                if not manual_room(cat, host) or host_of(host) in health.dead:
                    continue
                looking, on_site = f"Looking for {cat} books on {host} (page {page})", 0
                ctrl.set_activity(looking + "\u2026", category=cat)
                try:
                    extra = _accepted(discover_fn, {
                        **({"free_only": True} if site.free_only else {}),
                        **({"rate_limit": site.rate_limit} if site.rate_limit else {}),
                        "memo": memos.setdefault(host, discovery.Memo())})
                    new = discover_fn(host, site.adapter, cfg.categories[cat].genres, pages=1,
                                      limit=limit, start_page=page, skip=skip, **extra)
                    for c in new:
                        checkpoint()
                        listed += 1
                        on_site += 1
                        ctrl.set_activity(f"{looking}: {on_site} new so far, latest \u201c{c.title}\u201d")
                        found[normalize_url(c.url)] = (c, None)
                except RunStopped:
                    raise
                except Exception as e:  # noqa: BLE001 - one bad site must not stop the run
                    sm.errors.append(f"discovery {host}: {e}")
                    event(f"{host}: looking for {cat} books failed: {plain(e)}", logging.WARNING)
                    continue
                if on_site:
                    event(f"{host}: {on_site} new {cat} books found on page {page}")
                memo = memos[host]
                for failure in memo.failures:
                    event(f"{host}: {failure}", logging.WARNING)
                memo.failures.clear()
                if memo.dead:
                    site_changed(health.give_up(host_of(host), memo.dead))
            if page == 1 and cfg.search.enabled and only is None:
                for kw in cfg.categories[cat].keywords:
                    checkpoint()
                    ctrl.set_activity(f"Searching {cat} for \u201c{kw}\u201d\u2026", category=cat)
                    try:
                        for c in search_fn(kw, index=index, limit=cfg.search.per_query_limit,
                                           concurrency=cfg.search.sources_limit,
                                           **({"language": cfg.language}
                                              if cfg.language != "en" else {})):
                            checkpoint()
                            found[normalize_url(c.url)] = (c, None)
                    except RunStopped:
                        raise
                    except Exception as e:  # noqa: BLE001 - a failed search must not stop the run
                        sm.errors.append(f"search {kw!r}: {e}")

            for url, (c, nid) in list(found.items()):
                if host_of(c.url) in health.dead:   # else it could be picked over a copy that works
                    if nid is not None:
                        passed_over.setdefault(host_of(c.url), set()).add(nid)
                    del found[url]
            load = Counter(host_of(r["url"]) for r in state.novels_in_states(_TAKEN))
            # a book that failed before comes first, else better rated ones fill the quota and it never gets its turn
            failed_before = {r["url"] for r in state.all_novels("candidate") if state.get_stage(r["id"], "error")}
            ordered = spread_copies(sorted(found.values(), key=lambda x: (normalize_url(x[0].url) in failed_before, best(x[0])),
                                           reverse=True),
                                    cfg, state.decided_pairs(), load)
            if ru_manual_mode:
                ordered = interleave_russian(ordered, paid_hosts_set)
            for c, nid in ordered:
                checkpoint()
                if not wait_for_capacity(cat):
                    break
                if passes[cat] > 1 and (state.find_by_url(normalize_url(c.url)) or {}).get("id") in attempted:
                    continue
                if not manual_room(cat, c.url, nid):
                    continue
                if not wait_for_capacity(cat):   # the wait above may have filled the quota
                    break
                try:
                    consider(c, cat, nid)
                except (AIFatal, RunStopped):
                    raise
                except Exception as e:  # noqa: BLE001 - one bad novel must not stop the run
                    sm.errors.append(f"{c.url}: {e}")
            if not wait_for_capacity(cat) or (not listed and skipped[0] == skipped_before):
                break  # quota filled, or every listing has run out of novels

    fatal = False
    had = state.quota_status(run_id)
    event(f"{'continued' if resumed else 'started'}: "
          + ", ".join(f"{c} {had[c][0]} of {n}" if resumed else f"{c} {n}" for c, n in quotas.items()) + "; sites: "
          f"{', '.join(sites) if sites else 'all'}")
    if not ai:
        event("no AI key: books that pass the other checks are downloaded without an AI review, for you to judge",
              logging.WARNING)
    try:
        for r in state.all_novels("approved"):   # put back into a run, and not downloaded yet
            if (r["run_id"] and not r["file_path"] and mine(r["id"]) and not state.get_stage(r["id"], "manual")
                    and not _error_exhausted(state, r["id"])):
                ctrl.request_download(r["id"])
        collect_batches()
        while True:
            take_edits()
            while todo:
                work_through(todo.pop(0))
                take_edits()
            drain_held()
            take_retries()
            drain_later()
            harvest(wait=True, until_edit=True)   # the last downloads: the run is not over until they are filed
            take_retries()
            if not later and not ctrl.edited() and not pass_on_shares():   # ... and one that failed gets its second try
                break
        settle_extras()
        checkpoint()
        submit_batches()
        checkpoint()
        for host, why in health.dead.items():
            n = len(passed_over.get(host, ()))
            if host in switched_off and not n:
                continue
            sm.errors.append(f"{host} was not used: {why}" + (f"; {n} of its books left for a later run" if n else ""))
    except RunStopped:
        return finish_stopped()
    except AIFatal as e:  # no AI call can succeed: stop instead of failing on every novel
        fatal = True
        sm.errors.append(f"run stopped: {e}")
        try:   # the handlers beside this one do not cover what is raised in here
            harvest(wait=True)   # books already on their way are still worth filing
            if ctrl.is_stopped():
                raise RunStopped()
        except RunStopped:
            return finish_stopped()
        except BaseException as e2:
            finish_failed(e2)
            raise
    except BaseException as e:
        finish_failed(e)
        raise
    for ex in executors.values():
        ex.shutdown()

    sm.quotas = state.quota_status(run_id)
    sm.usage = getattr(reviewer, "usage_text", lambda: "")()
    log.info("run #%s finished:\n%s", run_id, sm.text())
    short = any(g < w for g, w in sm.quotas.values())
    state.finish_run(run_id, "failed" if fatal else "short" if short else "finished", sm.text())
    if not fatal and not short and missing(state, run_id):   # you raised a number in the very last moment
        state.finish_run(run_id, "short", sm.text())
    return sm
