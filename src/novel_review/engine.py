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
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

_ZIP_RE = re.compile(r"^\w+ \([^)]*\):\s*(.+\.zip)\s*$", re.MULTILINE)
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


class EngineError(RuntimeError):
    """lncrawl is missing, failed, or produced output we cannot read."""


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
    return _ANSI_RE.sub("", proc.stdout)


def _crawl(url, extra, fmt, exe, timeout) -> Path:
    out = _run(["crawl", url, "--noin", "--format", fmt, *extra], exe, timeout)
    m = _ZIP_RE.search(out)
    if not m:
        raise EngineError(f"no output file reported by lncrawl: {out[-500:]}")
    path = Path(m.group(1))
    if not path.is_file():
        raise EngineError(f"lncrawl output file missing: {path}")
    return path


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
    """Metadata plus the first ``first`` and latest ``last`` chapters. lncrawl has no middle range."""
    extra = []
    if first:
        extra += ["--first", str(first)]
    if last:
        extra += ["--last", str(last)]
    if not extra:
        raise ValueError("first and last cannot both be 0")
    meta, chapters = _load_zip(_crawl(url, extra, "json", exe, timeout))
    wanted = (chapters[:first] if first else []) + (chapters[-last:] if last else [])
    seen: set[int] = set()
    return meta, [c for c in wanted if not (c.serial in seen or seen.add(c.serial))]


def download(url: str, out_dir, rate_limit: float | None = None, exe=None,
             timeout: float = 6 * 3600) -> Path:
    """Download the whole novel as EPUB (resumable) and copy it into ``out_dir``."""
    extra = ["--all", "--resume"]
    if rate_limit is not None:
        extra += ["--rate-limit", str(rate_limit)]
    src = _crawl(url, extra, "epub", exe, timeout)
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
