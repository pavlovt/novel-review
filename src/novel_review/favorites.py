"""Favorite books: looking at each one's source for new chapters, and downloading them.
A library: no CLI or HTTP code.

A book's own `chapters` is the count its source listed for the file you have. A check asks the
same source again and compares the two. The number of files inside the EPUB is never compared
with a site's number, because the two are counted differently; but where a site's count is its
latest chapter's number, the same number in your file's last chapters counts too (the listing
may have been read days before the download)."""
from __future__ import annotations

import logging
import re
import shutil
import threading
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import adding, engine, library, russian_sources, runner
from .config import Config
from .dedup import fetch_url
from .library import LibraryError
from .sources_index import host_of
from .state import State

log = logging.getLogger(__name__)
_monotonic, _sleep = time.monotonic, time.sleep   # the pacing clock (tests replace these)
# sites whose chapter count is read from the latest chapter's title ("Chapter 590: ...")
_NUMBERED_HOSTS = {"novelfull.com", "readnovelfull.com", "freewebnovel.com", "novelcool.com"}
_HEADING = re.compile(rb"<(h1|h2|title)\b[^>]*>(.*?)</\1>", re.DOTALL | re.IGNORECASE)
_NUMBER = re.compile(rb"Chapter\s+(\d+)", re.IGNORECASE)


class CheckError(Exception):
    """Why a source gives no chapter count."""


def config_for(cfgs: dict[str, Config], url: str) -> Config:
    """The config that knows the book's site (Russian sites are in config.ru.yaml), else the first."""
    host = host_of(url)
    return next((c for c in cfgs.values() if host in c.sites), next(iter(cfgs.values())))


def source_count(cfg: Config, row: dict) -> int:
    """How many chapters the book's source lists now. CheckError when it cannot be told."""
    url = fetch_url(row)
    host = host_of(url)
    if row.get("site") == "local" or url.startswith("file:"):
        raise CheckError("added from a file, so it has no source to check")
    if host == "fb2.top":
        raise CheckError("fb2.top counts pages, not chapters")
    if host == "litmarket.ru":   # its book page lists no count; its reader does
        count = len(russian_sources._litmarket_reader_data(url, russian_sources.http_get)[2])
    else:
        candidate = adding.fetch_candidate(cfg, url)
        if not candidate.title:   # a block or error page, not the novel
            raise CheckError("the page could not be read")
        count = candidate.chapters
    if not count:
        raise CheckError("the source gave no chapter count")
    return count


def last_chapter_number(path: str | Path) -> int | None:
    """The highest "Chapter N" among the headings of the EPUB's last chapters."""
    try:
        with zipfile.ZipFile(path) as z:
            names = sorted((n for n in z.namelist() if Path(n).name.startswith("chapter_")),
                           key=lambda n: Path(n).name)
            numbers = [int(m.group(1)) for n in names[-5:]
                       for heading in _HEADING.finditer(z.read(n))
                       if (m := _NUMBER.search(heading.group(2)))]
    except (OSError, zipfile.BadZipFile):
        return None
    return max(numbers, default=None)


def _count_from_file(state: State, nid: int, listed: int) -> None:
    """Raise the book's count to the chapter number its file already reaches (never past what the
    site lists), so chapters you have are not reported as new."""
    book = state.get_novel(nid)
    if not book["file_path"] or host_of(fetch_url(book)) not in _NUMBERED_HOSTS:
        return
    if book["chapters"] is not None and book["chapters"] >= listed:
        return
    number = last_chapter_number(book["file_path"])
    if number and number > (book["chapters"] or 0):
        state.set_chapters(nid, min(number, listed))


def _reason(error: Exception) -> str:
    """A failure in one line short enough for the report."""
    text = str(error) or type(error).__name__
    if "CertificateVerifyError" in text:
        return "the site's security certificate is not accepted (it may have expired)"
    return " ".join(text.split(" [retry")[0].split())[:200]


def status(book: dict) -> tuple[str, int | None]:
    """(kind, new chapters) of a book from `State.favorites`: 'new' (with how many), 'current',
    'fewer' (the source lists fewer than you have), 'unknown' (your own count is not known, and
    nothing was added since the first check), 'error' or 'unchecked'."""
    check = book["favorite"]
    if check["error"]:
        return "error", None
    if check["seen"] is None:
        return "unchecked", None
    have = book["chapters"]
    if have is None:
        added = check["seen"] - check["first_seen"]
        return ("new", added) if added > 0 else ("unknown", None)
    if check["seen"] > have:
        return "new", check["seen"] - have
    return ("fewer", None) if check["seen"] < have else ("current", 0)


# the one background job -------------------------------------------------------
@dataclass
class Job:
    kind: str                       # "check" or "update"
    started: float
    total: int = 0
    done: int = 0
    current: str = ""
    finished: float | None = None
    messages: list[tuple[bool, str]] = field(default_factory=list)   # (went well, what happened)
    thread: threading.Thread | None = None

    @property
    def elapsed(self) -> int:
        return int((self.finished or _monotonic()) - self.started)


class Jobs:
    """One check or update at a time, on a background thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.job: Job | None = None

    def running(self) -> bool:
        job = self.job
        return job is not None and job.finished is None

    def start(self, kind: str, work: Callable[[Job], None]) -> bool:
        """False when a job is going already."""
        with self._lock:
            if self.running():
                return False
            job = self.job = Job(kind, _monotonic())

        def run() -> None:
            try:
                work(job)
            except Exception as e:  # noqa: BLE001 - shown on the page, never lost in a thread
                log.exception("favorites %s failed", kind)
                job.messages.append((False, f"the {kind} stopped: {e}"))
            finally:
                job.current = ""
                job.finished = _monotonic()

        job.thread = threading.Thread(target=run, daemon=True)
        job.thread.start()
        return True


def check_all(job: Job, db_path, cfgs: dict[str, Config],
              count_fn: Callable = source_count) -> None:
    """Ask every favorite's source how many chapters it lists. Each answer is saved at once; a
    source that fails is recorded and does not stop the others."""
    with State(db_path) as state:
        books = state.favorites()
        job.total = len(books)
        last: dict[str, float] = {}   # host -> when its previous request started
        for book in books:
            job.current = book["title"]
            url = fetch_url(book)
            host, cfg = host_of(url), config_for(cfgs, url)
            site = cfg.sites.get(host)
            gap = 1 / site.rate_limit if site and site.rate_limit else 1.0
            if host in last and (wait := last[host] + gap - _monotonic()) > 0:
                _sleep(wait)
            last[host] = _monotonic()
            try:
                listed = count_fn(cfg, book)
                _count_from_file(state, book["id"], listed)
                state.record_check(book["id"], seen=listed)
            except Exception as e:  # noqa: BLE001 - one dead source must not end the check
                log.warning("#%s: check failed: %s", book["id"], e)
                state.record_check(book["id"], error=_reason(e))
            job.done += 1


def update_book(state: State, cfgs: dict[str, Config], nid: int,
                count_fn: Callable = source_count,
                download_fn: Callable = engine.download) -> str:
    """Download a favorite again and keep the new file if it holds more. Returns what happened.
    Takes the run lock of the book's language (runner.RunLocked if a run holds it)."""
    row = state.get_novel(nid)
    if row is None or state.get_favorite(nid) is None:
        raise LibraryError(f"book #{nid} is not in Favorites")
    cfg = config_for(cfgs, fetch_url(row))
    all_cfgs = list(cfgs.values())
    # counted first: chapters published during the download are then found next time
    count = count_fn(cfg, row)
    state.record_check(nid, seen=count)
    lock = runner.book_lock(state, cfg, row, all_cfgs)
    runner._acquire(lock)
    try:
        tmp = library.inbox_dir(cfg, library.book_language(state, row, all_cfgs)) / f".tmp-{nid}"
        try:
            path = runner._download_file(cfg, {**row, "chapters": count}, download_fn, tmp)
            gained = library.replace_epub(state, cfg, nid, path, count, cfgs=all_cfgs)
            _count_from_file(state, nid, count)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    finally:
        lock.unlink(missing_ok=True)
    if gained == 0:
        return "the new download has no more chapters than your file, so your file was kept"
    if gained is None:
        return "downloaded a longer file (its chapters cannot be counted)"
    return f"downloaded, {gained} chapters added"


def update_books(job: Job, db_path, cfgs: dict[str, Config], ids: list[int],
                 count_fn: Callable = source_count,
                 download_fn: Callable = engine.download) -> None:
    job.total = len(ids)
    with State(db_path) as state:
        for nid in ids:
            book = state.get_novel(nid)
            title = book["title"] if book else f"#{nid}"
            job.current = title
            try:
                job.messages.append((True, f"{title}: {update_book(state, cfgs, nid, count_fn, download_fn)}"))
            except runner.RunLocked:
                job.messages.append((False, f"{title}: a run is going, so nothing more was downloaded. "
                                            "Try again when it has finished."))
                break
            except Exception as e:  # noqa: BLE001 - one book must not stop the rest
                log.warning("#%s: update failed: %s", nid, e)
                job.messages.append((False, f"{title}: {_reason(e)}"))
            job.done += 1
