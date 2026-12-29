"""Find sites that novel-review can use: of the sites lncrawl can download from, those that answer,
whose pages one of our layouts reads, and that really deliver chapters."""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

from . import discovery, engine
from .site_health import plain
from .sources_index import SourceIndex, host_of

log = logging.getLogger(__name__)
WORKERS = 24
# the layouts more than one site uses, most common first
SHARED = {"en": ("novelfullnet", "freewebnovel", "novelfull", "readnovelfull", "madara"), "ru": ()}
# known to be big and readable: tested first, so that they show up early
LIKELY = ("novelfull.net", "novgo.net", "novelfull.com", "readnovelfull.com", "freewebnovel.com",
          "bednovel.com", "lightnovelheaven.com")


@dataclass
class Result:
    host: str
    ok: bool
    why: str = ""                 # what is wrong, when not ok
    adapter: str | None = None
    example: str = ""
    chapters: int | None = None

    @property
    def size(self) -> int:
        return self.chapters or 0


def candidates(index: SourceIndex, language: str, known: set[str]) -> list[str]:
    """Hosts lncrawl can download from in this language, without machine translations and the known ones."""
    hosts = {h for s in index.sources if s.language == language and not s.is_disabled and not s.has_mtl
             for h in s.hosts} - {host_of(k) for k in known}
    return sorted(hosts, key=lambda h: (LIKELY.index(h) if h in LIKELY else len(LIKELY), h))


def quick_scraper(base: str):
    """A scraper that gives up fast: most of the sites are long gone."""
    from scraper import Scraper, ScraperConfig
    return Scraper(origin=base, config=ScraperConfig(max_attempts=1, max_rotations=0, timeout=(8, 15)))


def check(host: str, genre: str = "Fantasy", adapters=SHARED["en"], make: Callable = quick_scraper,
          sample: Callable = engine.sample, gate: threading.Semaphore | None = None) -> Result:
    """Test one site for real: its pages, then the first and last chapter of one of its books."""
    base = discovery.base_url(host)
    scraper = make(base)
    try:
        scraper.get_soup(base)
    except Exception as e:  # noqa: BLE001
        return Result(host, False, plain(e))
    moved = host_of(getattr(scraper, "last_url", "") or base)
    if moved and moved != host_of(host):
        return Result(host, False, f"it is now {moved}")
    problem = "its pages have a layout the app cannot read"
    for name in adapters:
        layout = discovery.LAYOUTS[name]
        try:
            items = layout.parse_listing(str(scraper.get_soup(layout.listing_url(base, genre, 1))), base)
        except Exception as e:  # noqa: BLE001 - not this layout
            log.debug("%s is not %s: %s", host, name, e)
            continue
        if len(items) < 3:
            continue
        tried = 0
        for item in items[:3]:
            try:
                novel = layout.parse_novel(str(scraper.get_soup(item.url)), item.url)
            except Exception as e:  # noqa: BLE001
                problem = f"its book pages cannot be read: {plain(e)}"
                continue
            if not novel.title or not novel.synopsis:
                problem = "its book pages have a layout the app cannot read"
                continue
            try:
                with gate or threading.Semaphore():
                    info, chapters = sample(item.url, first=1, last=1, timeout=180)
            except Exception as e:  # noqa: BLE001 - it may be this one book: a second one is tried
                problem = f"its chapters cannot be downloaded: {plain(e)}"
                tried += 1
                if tried == 2:
                    break
                continue
            if min((len(c.text) for c in chapters), default=0) < 500:
                return Result(host, False, "it has no text to read (comics, or locked chapters)", name)
            count = info.chapter_count if info else None
            # the list and the book page both may tell how long the book is
            real = max(novel.chapters or 0, getattr(item, "chapters", None) or getattr(item, "latest_chapter", None) or 0)
            if count and real and count < 0.9 * real:
                return Result(host, False, f"only {count} of {real} chapters can be downloaded", name)
            return Result(host, True, "", name, novel.title, real or count)
        return Result(host, False, problem, name)
    return Result(host, False, problem)


@dataclass
class Job:
    kind: str                                   # "find", "check" or "move"
    language: str
    total: int = 0
    done: int = 0
    current: str = ""
    started: float = field(default_factory=time.monotonic)
    finished: float | None = None
    found: list[Result] = field(default_factory=list)
    failed: list[Result] = field(default_factory=list)
    messages: list[tuple[bool, str]] = field(default_factory=list)
    stopping: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None

    @property
    def elapsed(self) -> int:
        return int((self.finished or time.monotonic()) - self.started)


class SiteJobs:
    """One search, check or move at a time, on a background thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.job: Job | None = None

    def running(self) -> bool:
        return self.job is not None and self.job.finished is None

    def start(self, kind: str, language: str, work: Callable[[Job], None]) -> bool:
        with self._lock:
            if self.running():
                return False
            job = self.job = Job(kind, language)

        def run() -> None:
            try:
                work(job)
            except Exception as e:
                log.exception("site %s failed", kind)
                job.messages.append((False, f"it stopped: {e}"))
            finally:
                job.current, job.finished = "", time.monotonic()

        job.thread = threading.Thread(target=run, daemon=True)
        job.thread.start()
        return True


def test_all(job: Job, tests: dict[str, tuple[str, ...]], genre: str, check_fn: Callable = check,
               workers: int = WORKERS) -> None:
    """Test every host of `tests` (host -> the layouts to try) and collect the results in `job`."""
    job.total = len(tests)
    gate = threading.Semaphore(3)      # each chapter test is an lncrawl process
    pool = ThreadPoolExecutor(workers)
    try:
        work = {pool.submit(lambda h=h, a=a: None if job.stopping.is_set() else check_fn(h, genre, a, gate=gate)): h
                for h, a in tests.items()}
        for f in as_completed(work):
            try:
                r = f.result()
            except Exception as e:  # noqa: BLE001 - one odd site must not end the search
                r = Result(work[f], False, plain(e))
            job.done += 1
            if r is None:
                continue
            job.current = r.host
            (job.found if r.ok else job.failed).append(r)
            log.info("site test: %s: %s", r.host, f"works ({r.adapter})" if r.ok else r.why)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
