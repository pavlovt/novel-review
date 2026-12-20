"""Discovery route (b): keyword search through the lncrawl CLI (PLAN 2b). Search returns only
title and URLs; metadata comes from `engine.info`. There is no rating, so these candidates rely
on the text checks and the AI review."""
from __future__ import annotations

import html
import re
from collections.abc import Callable

from .. import engine
from ..filters import Candidate
from ..sources_index import SourceIndex


def _plain(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", s or "")).strip()


def _hits(query: str, index: SourceIndex | None, limit: int, concurrency: int | None,
          language: str | None, search_fn: Callable) -> list:
    """Search hits for one keyword. With a `language` (and an index) only the searchable sources
    of that language are asked, one by one; without, lncrawl searches all of its sources."""
    if not language:
        return search_fn(query, limit=limit, concurrency=concurrency)
    if index is None:
        raise engine.EngineError(f"searching in {language!r} needs lncrawl's source index")
    hits: list = []
    for src in index.searchable(language):
        for host in sorted(src.hosts)[:1]:
            hits += search_fn(query, limit=limit, concurrency=concurrency, source=host)
    return hits


def search_candidates(query: str, index: SourceIndex | None = None, limit: int = 5,
                      concurrency: int | None = None,
                      search_fn: Callable = engine.search,
                      info_fn: Callable = engine.info,
                      language: str | None = None) -> list[Candidate]:
    """Candidates for one keyword. Mirrors on disabled or unknown sources are skipped when an
    index is given. Each hit's mirrors are tried in order until one returns metadata; a hit
    with no usable URL, or whose every mirror fails, is dropped. `language` limits the search to
    the sources of that language, and drops any hit whose source is of another language."""
    out: list[Candidate] = []
    for hit in _hits(query, index, limit, concurrency, language, search_fn)[:limit * 3]:
        urls = [u for u in hit.urls if (index is None or index.can_download(u))
                and (not language or (index.find(u) and index.find(u).language == language))]
        for url in urls:
            try:
                i = info_fn(url)
            except engine.EngineError:
                continue
            src = index.find(url) if index else None
            out.append(Candidate(
                url=url, title=i.title or hit.title, author=i.authors or None,
                synopsis=_plain(i.synopsis), tags=list(i.tags), status=hit.status or None,
                chapters=i.chapter_count or None,
                has_mtl=bool(i.mtl or (src and src.has_mtl))))
            break
    return out
