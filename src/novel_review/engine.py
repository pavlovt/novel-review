"""Wrapper around the lncrawl command-line program (GPL-3.0, so run as a subprocess only).

lncrawl writes a zip of JSON files per run and prints its path on stdout. Its cache is
cumulative: chapters fetched by earlier runs stay in the zip, so a sample picks chapters by
serial number (lowest ``first``, highest ``last``) instead of trusting the zip's whole content.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import html
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import memory
from .site_health import is_certificate_error

log = logging.getLogger(__name__)

# lncrawl's last line: "json (48 KB): <path>.json.zip" for samples, "epub (59 KB): <path>.epub" for books
_ZIP_RE = re.compile(r"^\w+ \([^)]*\):\s*(.+\.(?:zip|epub))\s*$", re.MULTILINE)
# lncrawl's own database or settings file was in use by another lncrawl at that moment: nothing to do with the book or site
_BUSY_RE = re.compile(r"OperationalError\) (disk I/O error|database is locked|unable to open database file)"
                      r"|PermissionError: \[WinError (5|32)\][^|]*config\.json")
_BUSY_WAITS = (3, 10)
_SLEPT = 30   # a gap this long between two looks at a running program is the computer's sleep
_FRAME_RE = re.compile("[\u2500\u256d\u256e\u2570\u256f]+|[+]?-{5,}[+]?")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


# the banner lncrawl prints for the novel: "33 volumes, 3273 chapters"
_BANNER_RE = re.compile(r"(\d+) volumes?, (\d+) chapters?")
# a download counts as complete when the EPUB holds at least this share of the chapters lncrawl listed
MIN_COMPLETE = 0.95
# ... and at least this share of the chapters the site's own page lists (see check_against_site)
MIN_VS_SITE = 0.4
# silence after which a download counts as hung; binding a book of thousands of chapters is silent
DOWNLOAD_STALL = 900


class EngineError(RuntimeError):
    """lncrawl is missing, failed, or produced output we cannot read."""


class NoOutputError(EngineError):
    """lncrawl exited normally but named no output file (``out`` is what it printed)."""

    def __init__(self, message: str, out: str = ""):
        super().__init__(message)
        self.out = out


class CannotStart(EngineError):
    """Windows had no memory or other resources to start lncrawl: the machine's trouble for the
    moment, not the book's or the site's."""


# how long to wait before each new try (the same schedule as for the Anthropic API: about an hour)
MEMORY_WAITS = (15, 30, 60, 120) + (300,) * 11
# exit codes of a process Windows could not start: commit limit, no memory, insufficient resources
_NO_START_CODES = {0xC000012D, 0xC0000017, 0xC000009A}
# ... and the errors of starting one (or of lncrawl loading its parts): memory, resources, paging file
_NO_START_WINERRORS = {8, 1450, 1455}
_NO_START_RE = re.compile(r"\[WinError (8|1450|1455)\]|paging file is too small")
# what lncrawl says when it started and then got no memory: Python's error, which ends a traceback at the
# start of its line (the frames above may show the word too), and argon2's own words for it
_OUT_OF_MEMORY_RE = re.compile(r"^MemoryError\b|Memory allocation error", re.MULTILINE)
_waiter = threading.local()


def _sleep(wait: float, error: CannotStart) -> bool:
    """The wait of a caller that shows no live state: a couple of minutes in all, then it gives up."""
    if wait >= MEMORY_WAITS[3]:
        return False
    time.sleep(wait)
    return True


@contextlib.contextmanager
def waiting_with(wait: Callable[[float, CannotStart], bool]):
    """While lncrawl cannot be started, this thread waits by calling `wait(seconds, error)`, which
    returns False to give up."""
    before = getattr(_waiter, "wait", None)
    _waiter.wait = wait
    try:
        yield
    finally:
        _waiter.wait = before


def when_there_is_memory(call: Callable, what: str):
    """`call()`, tried again after longer and longer waits while this program has no memory for it.
    Raises CannotStart when the memory does not come back."""
    for wait in (*MEMORY_WAITS, None):
        try:
            return call()
        except MemoryError as e:
            error = CannotStart(f"Windows is out of virtual memory: {what}")
            log.warning("%s; %s", error, memory.report())
            if wait is None or not (getattr(_waiter, "wait", None) or _sleep)(wait, error):
                raise error from e


def _no_error_box() -> None:
    """Keep Windows from showing "the application was unable to start correctly" for lncrawl: the
    failed process stays until someone closes the box. Child processes inherit this setting."""
    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32
        kernel32.SetErrorMode(kernel32.GetErrorMode() | 0x0001)   # SEM_FAILCRITICALERRORS


@dataclass
class Chapter:
    serial: int
    title: str
    url: str
    html: str

    @property
    def text(self) -> str:
        t = re.sub(r"</p>|<br\s*/?>", "\n", self.html)
        return html.unescape(re.sub(r"<[^>]+>", "", t)).strip()


@dataclass
class NovelInfo:
    title: str
    url: str
    domain: str = ""
    authors: str = ""
    synopsis: str = ""
    tags: list[str] = field(default_factory=list)
    language: str = ""
    mtl: bool = False
    chapter_count: int = 0
    cover_url: str = ""


# a windowless desktop app must not flash a console for every lncrawl call
_NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def find_lncrawl(path: str | os.PathLike | None = None) -> str:
    """The lncrawl executable: explicit path, else PATH, else pipx's default bin directory."""
    if path:
        return str(path)
    found = shutil.which("lncrawl") or shutil.which("lncrawl", path=str(Path.home() / ".local" / "bin"))
    if not found:
        raise EngineError("lncrawl not found: install it with `pipx install lightnovel-crawler`")
    return found


class Stalled(subprocess.TimeoutExpired):
    """The program gave no output for too long (`timeout` is how long)."""


def _kill_tree(proc: subprocess.Popen) -> None:
    """lncrawl.exe is a launcher: the crawl itself is a child process of it."""
    if os.name == "nt":
        with contextlib.suppress(OSError):   # no memory for taskkill: the launcher is killed below
            subprocess.call(["taskkill", "/T", "/F", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **_NO_WINDOW)
    proc.kill()


def _execute(cmd: list[str], *, timeout: float, stall: float, env: dict, **popen
             ) -> subprocess.CompletedProcess:
    """Run `cmd` and collect its output. lncrawl reports every chapter it fetches, so silence for
    `stall` seconds means it hangs: it is then killed instead of being waited for until `timeout`.
    Time the computer was asleep counts toward neither limit.

    stdin must be closed: the desktop app's server keeps a thread blocked reading its own stdin,
    and a Python child that inherits that pipe hangs on Windows before it runs any code."""
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env, **popen)
    got: tuple[list[bytes], list[bytes]] = ([], [])
    started = last = tick = time.monotonic()

    def read(stream, chunks: list[bytes]) -> None:
        nonlocal last
        while data := stream.read1(65536):
            chunks.append(data)
            last = time.monotonic()

    readers = [threading.Thread(target=read, args=a, daemon=True)
               for a in ((proc.stdout, got[0]), (proc.stderr, got[1]))]
    for t in readers:
        t.start()

    def text(i: int) -> str:
        return b"".join(got[i]).decode("utf-8", "replace").replace("\r\n", "\n")

    while True:
        try:
            proc.wait(0.5)
            break
        except subprocess.TimeoutExpired:
            now = time.monotonic()
            if now - tick > _SLEPT:   # half a second's wait took this long: the computer slept
                started += now - tick
                last = now
            tick = now
            if now - started < timeout and now - last < stall:
                continue
        _kill_tree(proc)
        for t in readers:
            t.join(5)
        if now - started >= timeout:
            raise subprocess.TimeoutExpired(cmd, timeout, text(0), text(1))
        raise Stalled(cmd, stall, text(0), text(1))
    for t in readers:
        t.join(30)
    return subprocess.CompletedProcess(cmd, proc.returncode, text(0), text(1))


def _run(args: list[str], exe: str | os.PathLike | None, timeout: float) -> str:
    return _run_full(args, exe, timeout)[0]


def _err_text(stderr: str) -> str:
    """The informative tail of lncrawl's stderr: its progress-bar lines and drawn frames are dropped."""
    lines = [ln.strip(" |\u2502") for ln in re.split(r"[\r\n]+", _FRAME_RE.sub(" ", _ANSI_RE.sub("", stderr)))
             if ln.strip(" |\u2502") and not ln.strip().startswith("Chapters:")]
    return " | ".join(lines)[-500:]


def _run_full(args: list[str], exe: str | os.PathLike | None, timeout: float,
              stall: float = 180) -> tuple[str, str]:
    """One lncrawl run, tried again when its database was busy, and, after a longer wait, when
    Windows could not start it."""
    for wait in MEMORY_WAITS:
        try:
            return _run_unbusy(args, exe, timeout, stall)
        except CannotStart as e:
            log.warning("%s; trying again in %s s", e, wait)
            if not (getattr(_waiter, "wait", None) or _sleep)(wait, e):
                raise
    return _run_unbusy(args, exe, timeout, stall)


def _run_unbusy(args: list[str], exe: str | os.PathLike | None, timeout: float,
                stall: float) -> tuple[str, str]:
    for wait in _BUSY_WAITS:
        try:
            return _run_once(args, exe, timeout, stall)
        except EngineError as e:
            if not _BUSY_RE.search(str(e)):
                raise
            log.warning("lncrawl's database or settings file was busy; trying again in %s s", wait)
            time.sleep(wait)
    return _run_once(args, exe, timeout, stall)


CRAWLERS_DIR = Path(__file__).parent / "lncrawl_sources"   # this app's own crawlers for lncrawl
_crawlers_lock = threading.Lock()
_crawlers_done: set[Path] = set()   # the lncrawl data folders that got the crawlers in this process


def lncrawl_data_dir(env=None, home: Path | None = None, windows: bool | None = None) -> Path:
    """lncrawl's data folder, found the way lncrawl finds it: LNCRAWL_DATA_PATH, else
    %APPDATA%\\LNCrawl on Windows and ~/.lncrawl elsewhere."""
    env = os.environ if env is None else env
    home = Path(home) if home else Path.home()
    if env.get("LNCRAWL_DATA_PATH"):
        return Path(env["LNCRAWL_DATA_PATH"]).absolute()
    if os.name == "nt" if windows is None else windows:
        return Path(env.get("APPDATA") or home) / "LNCrawl"
    return home / ".lncrawl"


def install_crawlers(data_dir: str | os.PathLike | None = None,
                     source_dir: str | os.PathLike | None = None) -> list[Path]:
    """Give lncrawl this app's own crawlers (lixnov.com): each file of `lncrawl_sources` is
    copied into lncrawl's user sources folder, from which lncrawl loads crawlers that are not in
    its own list. A copy that is already the same is left alone. Returns the files written."""
    src = Path(source_dir) if source_dir else CRAWLERS_DIR
    dst = (Path(data_dir) if data_dir else lncrawl_data_dir()) / "sources" / "novel_review"
    written = []
    for f in sorted(src.glob("*.py")):
        data, to = f.read_bytes(), dst / f.name
        if to.is_file() and to.read_bytes() == data:
            continue
        dst.mkdir(parents=True, exist_ok=True)
        tmp = to.with_name(f"_{to.name}.{os.getpid()}.tmp")   # lncrawl skips files that start with _
        tmp.write_bytes(data)
        os.replace(tmp, to)
        written.append(to)
    return written


def _ensure_crawlers() -> None:
    """`install_crawlers` once per process and data folder; a failure is logged, not raised:
    every other site still works without them."""
    try:
        where = lncrawl_data_dir()
        with _crawlers_lock:
            if where in _crawlers_done:
                return
            for f in install_crawlers(where):
                log.info("lncrawl crawler installed: %s", f)
            _crawlers_done.add(where)
    except OSError as e:
        log.warning("this app's lncrawl crawlers could not be installed: %s", e)


def _run_once(args: list[str], exe: str | os.PathLike | None, timeout: float,
              stall: float) -> tuple[str, str]:
    """(stdout, stderr) of one lncrawl run; stdout has its ANSI codes removed."""
    _ensure_crawlers()
    # COLUMNS stops rich from wrapping the artifact path across lines.
    env = {**os.environ, "COLUMNS": "1000", "NO_COLOR": "1"}
    cmd = [find_lncrawl(exe), *args]
    what, started = " ".join(args), time.monotonic()
    log.info("lncrawl %s: started", what)
    _no_error_box()
    try:
        proc = _execute(cmd, timeout=timeout, stall=stall, env=env, **_NO_WINDOW)
    except OSError as e:
        if getattr(e, "winerror", None) not in _NO_START_WINERRORS and e.errno != errno.ENOMEM:
            raise
        log.error("lncrawl %s: could not be started: %s", what, e)
        log.error("when lncrawl could not be started: %s", memory.report())
        raise CannotStart(f"Windows could not start lncrawl, it is out of virtual memory: {e}") from e
    except subprocess.TimeoutExpired as e:
        said = _err_text(e.stderr or "") or _banner_free(e.output or "")[-300:] or "nothing at all"
        why = (f"lncrawl gave no output for {stall:.0f}s and was stopped" if isinstance(e, Stalled)
               else f"lncrawl timed out after {timeout}s")
        log.error("lncrawl %s: %s; it had said: %s", what, why, said)
        raise EngineError(f"{why}; it had said: {said}") from e
    took = time.monotonic() - started
    if proc.returncode == 0:
        log.info("lncrawl %s: done in %.0f s", what, took)
    else:
        log.error("lncrawl %s: exit code %s after %.0f s: %s", what, proc.returncode, took,
                  _err_text(proc.stderr) or proc.stdout[-500:])
        said = _err_text(proc.stderr) or proc.stdout[-500:]
        if proc.returncode in _NO_START_CODES or _NO_START_RE.search(proc.stderr):
            log.error("when lncrawl could not be started: %s", memory.report())
            raise CannotStart(f"Windows could not start lncrawl, it is out of virtual memory "
                              f"(exit code {proc.returncode}): {said}")
        if _OUT_OF_MEMORY_RE.search(_ANSI_RE.sub("", proc.stderr)):
            log.error("when lncrawl ran out of memory: %s", memory.report())
            raise CannotStart(f"lncrawl ran out of memory, Windows is out of virtual memory "
                              f"(exit code {proc.returncode}): {said}")
        raise EngineError(f"lncrawl failed ({proc.returncode}): {said}")
    return _ANSI_RE.sub("", proc.stdout), proc.stderr


def _crawl_full(url, extra, fmt, exe, timeout, stall=180) -> tuple[Path, str]:
    """(output file, stdout) of one crawl."""
    out, err = _run_full(["crawl", url, "--noin", "--format", fmt, *extra], exe, timeout, stall)
    m = _ZIP_RE.search(out)
    if not m:
        # the banner box on stdout says nothing; why lncrawl gave up is on stderr
        why = _err_text(err) or "(no error output)"
        log.error("lncrawl crawl %s: no output file: %s", url, why)
        raise NoOutputError(
            f"no output file reported by lncrawl; stderr: {why}; stdout: {_banner_free(out)[-200:]}", out)
    path = Path(m.group(1))
    if not path.is_file():
        raise EngineError(f"lncrawl output file missing: {path}")
    return path, out


def _crawl(url, extra, fmt, exe, timeout) -> Path:
    return _crawl_full(url, extra, fmt, exe, timeout)[0]


def _banner_free(out: str) -> str:
    """lncrawl's stdout without the box it draws around the novel's title."""
    return " ".join(re.sub(r"[─│┌┐└┘]", " ", out).split())


def _load_zip(path: Path) -> tuple[NovelInfo, list[Chapter]]:
    def load(zf, name):
        return json.loads(zf.read(name).decode("utf-8-sig"))

    with zipfile.ZipFile(path) as zf:
        meta = load(zf, "meta.json")
        chapters = [
            Chapter(d["serial"], d["title"], d["url"], d.get("content") or "")
            for n in zf.namelist()
            if n.endswith(".json") and n != "meta.json"
            for d in [load(zf, n)]
        ]
    info = NovelInfo(
        title=meta.get("title", ""), url=meta.get("url", ""), domain=meta.get("domain", ""),
        authors=meta.get("authors", ""), synopsis=meta.get("synopsis", ""),
        tags=list(meta.get("tags") or []), language=meta.get("language", ""),
        mtl=bool(meta.get("mtl")), chapter_count=meta.get("chapter_count", 0),
        cover_url=meta.get("cover_url", ""),
    )
    return info, sorted(chapters, key=lambda c: c.serial)


def info(url: str, exe=None, timeout: float = 300) -> NovelInfo:
    """Novel metadata (fetches one chapter too: lncrawl has no metadata-only mode)."""
    return _load_zip(_crawl(url, ["--first", "1"], "json", exe, timeout))[0]


def sample(url: str, first: int = 3, last: int = 1, exe=None, timeout: float = 600
           ) -> tuple[NovelInfo, list[Chapter]]:
    """Metadata plus the first ``first`` and latest ``last`` chapters. lncrawl has no middle range.

    lncrawl 4.14 does not combine ``--first`` and ``--last`` in one run: ``--last`` wins and the
    opening chapters are never fetched. So each is its own crawl, and the chapters are taken from
    the zip of the crawl that asked for them.
    """
    if not first and not last:
        raise ValueError("first and last cannot both be 0")
    meta: NovelInfo | None = None
    wanted: list[Chapter] = []
    if first:
        meta, chapters = _load_zip(_crawl(url, ["--first", str(first)], "json", exe, timeout))
        wanted += chapters[:first]
    if last:
        meta, chapters = _load_zip(_crawl(url, ["--last", str(last)], "json", exe, timeout))
        wanted += chapters[-last:]
    seen: set[int] = set()
    return meta, [c for c in wanted if not (c.serial in seen or seen.add(c.serial))]


def epub_chapter_count(path: Path) -> int:
    """Chapters inside an EPUB written by lncrawl (one ``chapter_NNNNN.xhtml`` each)."""
    try:
        with zipfile.ZipFile(path) as z:
            return sum(1 for n in z.namelist() if Path(n).name.startswith("chapter_"))
    except zipfile.BadZipFile as e:
        raise EngineError(f"lncrawl wrote an unreadable EPUB: {path}") from e


def check_against_site(path: Path, site_chapters: int | None) -> None:
    """Refuse an EPUB with far fewer chapters than the site itself lists for the novel.

    lncrawl's own count cannot catch a source that only reads part of the chapter list: its
    libread.com source stops at the first 40 chapters and reports 40 as the total. The site's
    number is not exact either (novelcool lists 82 for a book that has 46), so only a big gap
    counts. A file that is not a zip is not ours to judge.
    """
    if not site_chapters or not zipfile.is_zipfile(path):
        return
    have = epub_chapter_count(path)
    if have < site_chapters * MIN_VS_SITE:
        raise EngineError(f"truncated download: {have} chapters in {path.name}, the site lists {site_chapters}")


def _download_once(url: str, base: list[str], exe, timeout: float) -> Path:
    try:
        src, out = _crawl_full(url, [*base, "--resume"], "epub", exe, timeout, DOWNLOAD_STALL)
    except NoOutputError as e:
        if "already downloaded" not in e.out:
            raise
        # With every chapter already cached, --resume makes lncrawl name no file at all. Without
        # it, lncrawl builds the book from the cache.
        src, out = _crawl_full(url, base, "epub", exe, timeout, DOWNLOAD_STALL)
    m = _BANNER_RE.search(out)
    listed = int(m.group(2)) if m else 0
    have = epub_chapter_count(src)
    if listed and have < listed * MIN_COMPLETE:
        raise EngineError(f"incomplete download: {have} of {listed} chapters in {src.name}")
    return src


def download(url: str, out_dir, rate_limit: float | None = None, exe=None,
             timeout: float = 6 * 3600, attempts: int = 2, retry_wait: float = 30.0) -> Path:
    """Download the whole novel as EPUB and copy it into ``out_dir``.

    The book is only handed over when it holds (nearly) every chapter lncrawl listed, so a
    truncated download never reaches the inbox. A failed attempt is retried after `retry_wait`
    seconds; lncrawl's ``--resume`` then fetches only what is missing. A missing lncrawl or a
    timeout is not retried.
    """
    base = ["--all"]
    if rate_limit is not None:
        base += ["--rate-limit", str(rate_limit)]
    for attempt in range(max(1, attempts)):
        if attempt:
            time.sleep(retry_wait)
        try:
            src = _download_once(url, base, exe, timeout)
            break
        except EngineError as e:
            if (attempt + 1 >= attempts or "lncrawl not found" in str(e) or "timed out" in str(e)
                    or isinstance(e, CannotStart) or is_certificate_error(e)):
                raise
            log.warning("download of %s failed, trying again in %.0f s: %s", url, retry_wait, e)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    return Path(shutil.copy2(src, out / src.name))


@dataclass
class SearchHit:
    title: str
    urls: list[str] = field(default_factory=list)   # one per mirror/source
    status: str = ""


_HIT_RE = re.compile(r"^\W*(.+?)\s+\((\d+) results?\)\s*$")
_URL_RE = re.compile(r"^\s*\W*\s*(https?://\S+)\s*$")


def parse_search(out: str) -> list[SearchHit]:
    """Parse `lncrawl search` stdout: a '<title> (N results)' line, then one URL line per source,
    each optionally followed by a status line. Other lines (source errors) are ignored."""
    hits: list[SearchHit] = []
    for line in out.splitlines():
        if m := _HIT_RE.match(line):
            hits.append(SearchHit(m.group(1).strip()))
        elif hits and (u := _URL_RE.match(line)):
            hits[-1].urls.append(u.group(1))
        elif hits and line.startswith("    ") and line.strip() in ("ongoing", "completed") \
                and not hits[-1].status:
            hits[-1].status = line.strip()
    return [h for h in hits if h.urls]


def search(query: str, limit: int = 5, concurrency: int | None = None, source: str | None = None,
           exe=None, timeout: float = 300) -> list[SearchHit]:
    """Keyword search across lncrawl's searchable sources (title and URLs only)."""
    args = ["search", query, "--limit", str(limit)]
    if concurrency:
        args += ["--concurrency", str(concurrency)]
    if source:
        args += ["--source", source]
    return parse_search(_run(args, exe, timeout))
