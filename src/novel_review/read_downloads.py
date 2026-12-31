"""Files for the books on the read list that have none: a book can be marked as read before it was
ever downloaded. A library: no CLI or HTTP code."""
from __future__ import annotations

import logging
import shutil
import threading
from collections.abc import Callable
from pathlib import Path

from . import cycle_store, engine, library, runner, samlib
from .config import Config
from .dedup import check_duplicate, fetch_url
from .favorites import Job, _monotonic, _reason, config_for
from .filters import Candidate
from .library import LibraryError
from .state import State

log = logging.getLogger(__name__)


def can_download(book: dict) -> bool:
    """A read book without a file that has a source to get one from."""
    return (book["state"] == "read" and not book["file_path"]
            and book["site"] != "local" and not book["url"].startswith("file:"))


def download_read(state: State, cfgs: dict[str, Config], nid: int,
                  download_fn: Callable = engine.download,
                  step: Callable[[int, int, str], None] | None = None) -> str:
    """Download a read book straight to the read folder; it stays read. Returns what happened.
    Takes the run lock of the book's language (runner.RunLocked if a run holds it)."""
    row = state.get_novel(nid)
    if row is None or not can_download(row):
        raise LibraryError("not a read book without a file, or it has no source to download from")
    cfg = config_for(cfgs, fetch_url(row))
    all_cfgs = list(cfgs.values())
    lock = runner.book_lock(state, cfg, row, all_cfgs)
    runner._acquire(lock)
    try:
        # under the lock, so that no run can be fetching a copy of it meanwhile
        have, _ = cycle_store.known_copies(
            state, row, [n for n in state.novels_in_states(("inbox", "downloaded", "read")) if n["file_path"]])
        copy = check_duplicate(Candidate.from_row(row), have, cfg.dedup, state.decided_pairs())
        if copy.kind == "duplicate":
            return f"not downloaded: you already have it from {copy.match.site}"
        tmp = library.inbox_dir(cfg, library.book_language(state, row, all_cfgs)) / f".tmp-{nid}"
        try:
            path = runner._download_file(cfg, runner.with_parts(state, row), download_fn, tmp, step)
            library.add_read_file(state, cfg, nid, path, cfgs=all_cfgs)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        state.clear_stages(nid, ["error", "manual"])   # an earlier failure no longer applies
        return "downloaded"
    except samlib.NoFreeCopy as e:
        state.set_stage(nid, "manual", "hold", str(e))
        raise
    except engine.CannotStart:   # nothing against the book
        raise
    except Exception as e:
        state.set_stage(nid, "error", "hold", f"#{nid} download: {e}")
        raise
    finally:
        Path(lock).unlink(missing_ok=True)


class ReadDownloads:
    """One background thread; books added while it works join its queue."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.job: Job | None = None
        self._ids: list[int] = []

    def running(self) -> bool:
        job = self.job
        return job is not None and job.finished is None

    def waiting(self, nid: int) -> bool:
        """The book is downloading now or is queued."""
        with self._lock:
            return self.running() and nid in self._ids[self.job.done:]

    def add(self, db_path, cfgs: dict[str, Config], ids: list[int],
            download_fn: Callable = engine.download) -> None:
        with self._lock:
            if self.running():
                pending = self._ids[self.job.done:]
                self._ids += [i for i in ids if i not in pending]
                self.job.total = len(self._ids)
                return
            self._ids = list(dict.fromkeys(ids))
            job = self.job = Job("read", _monotonic(), total=len(self._ids))
            job.thread = threading.Thread(target=self._work, args=(job, db_path, cfgs, download_fn),
                                          daemon=True)
            job.thread.start()

    def _work(self, job: Job, db_path, cfgs, download_fn) -> None:
        try:
            with State(db_path) as state:
                while True:
                    with self._lock:   # "nothing left" and "finished" in one step: no book is missed
                        if job.done >= len(self._ids):
                            job.finished = _monotonic()
                            return
                        nid = self._ids[job.done]
                    self._one(job, state, cfgs, nid, download_fn)
                    with self._lock:
                        job.done += 1
        except Exception as e:
            log.exception("downloading read books failed")
            job.messages.append((False, f"the download stopped: {e}"))
        finally:
            job.current = ""
            job.finished = job.finished or _monotonic()

    @staticmethod
    def _one(job: Job, state: State, cfgs, nid: int, download_fn) -> None:
        book = state.get_novel(nid)
        title = job.current = book["title"] if book else f"#{nid}"

        def step(at: int, of: int, part: str) -> None:   # a cycle: which of its books
            job.current = f"{title}: book {at} of {of}, {part}"
        try:
            job.messages.append((True, f"{title}: {download_read(state, cfgs, nid, download_fn, step)}"))
        except runner.RunLocked:
            busy = (f"{title}: not downloaded, because a run or another download is going. "
                    "Try again when it has finished.")
            job.messages.append((False, busy))
        except samlib.NoFreeCopy:   # the sites tried are in its "manual" stage, on the book's page
            missing = (f"{title}: no complete free copy found. If you have the file, "
                       "import it on the book's page; the book stays read.")
            job.messages.append((False, missing))
        except Exception as e:  # noqa: BLE001 - one book must not stop the rest
            log.warning("#%s: download of a read book failed: %s", nid, e)
            job.messages.append((False, f"{title}: {_reason(e)}"))
