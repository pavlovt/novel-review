"""Wrapper around the lncrawl command-line program (GPL-3.0, so run as a subprocess only).

lncrawl writes a zip of JSON files per run and prints its path on stdout. Its cache is
cumulative: chapters fetched by earlier runs stay in the zip, so a sample picks chapters by
serial number (lowest ``first``, highest ``last``) instead of trusting the zip's whole content.
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

# lncrawl's last line: "json (48 KB): <path>.json.zip" for samples, "epub (59 KB): <path>.epub" for books
_ZIP_RE = re.compile(r"^\w+ \([^)]*\):\s*(.+\.(?:zip|epub))\s*$", re.MULTILINE)
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


# the banner lncrawl prints for the novel: "33 volumes, 3273 chapters"
_BANNER_RE = re.compile(r"(\d+) volumes?, (\d+) chapters?")
# a download counts as complete when the EPUB holds at least this share of the chapters lncrawl listed
MIN_COMPLETE = 0.95
# ... and at least this share of the chapters the site's own page lists (see check_against_site)
MIN_VS_SITE = 0.4


class EngineError(RuntimeError):
    """lncrawl is missing, failed, or produced output we cannot read."""


class NoOutputError(EngineError):
    """lncrawl exited normally but named no output file (``out`` is what it printed)."""

    def __init__(self, message: str, out: str = ""):
        super().__init__(message)
        self.out = out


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


def _run(args: list[str], exe: str | os.PathLike | None, timeout: float) -> str:
    return _run_full(args, exe, timeout)[0]


def _err_text(stderr: str) -> str:
    """The informative tail of lncrawl's stderr: its progress-bar lines are dropped."""
    lines = [ln.strip() for ln in re.split(r"[\r\n]+", stderr)
             if ln.strip() and not ln.strip().startswith("Chapters:")]
    return " | ".join(lines)[-500:]


def _run_full(args: list[str], exe: str | os.PathLike | None, timeout: float) -> tuple[str, str]:
    """(stdout, stderr) of one lncrawl run; stdout has its ANSI codes removed."""
    # COLUMNS stops rich from wrapping the artifact path across lines.
    env = {**os.environ, "COLUMNS": "1000", "NO_COLOR": "1"}
    try:
        proc = subprocess.run(
            [find_lncrawl(exe), *args],
            check=False, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=env, **_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as e:
        raise EngineError(f"lncrawl timed out after {timeout}s") from e
    if proc.returncode != 0:
        raise EngineError(f"lncrawl failed ({proc.returncode}): {proc.stderr[-500:] or proc.stdout[-500:]}")
    return _ANSI_RE.sub("", proc.stdout), proc.stderr


def _crawl_full(url, extra, fmt, exe, timeout) -> tuple[Path, str]:
    """(output file, stdout) of one crawl."""
    out, err = _run_full(["crawl", url, "--noin", "--format", fmt, *extra], exe, timeout)
    m = _ZIP_RE.search(out)
    if not m:
        # the banner box on stdout says nothing; why lncrawl gave up is on stderr
        why = _err_text(err) or "(no error output)"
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
        src, out = _crawl_full(url, [*base, "--resume"], "epub", exe, timeout)
    except NoOutputError as e:
        if "already downloaded" not in e.out:
            raise
        # With every chapter already cached, --resume makes lncrawl name no file at all. Without
        # it, lncrawl builds the book from the cache.
        src, out = _crawl_full(url, base, "epub", exe, timeout)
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
            if attempt + 1 >= attempts or "lncrawl not found" in str(e) or "timed out" in str(e):
                raise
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
