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


def search_candidates(query: str, index: SourceIndex | None = None, limit: int = 5,
                      concurrency: int | None = None,
                      search_fn: Callable = engine.search,
                      info_fn: Callable = engine.info) -> list[Candidate]:
    """Candidates for one keyword. Mirrors on disabled or unknown sources are skipped when an
    index is given. Each hit's mirrors are tried in order until one returns metadata; a hit
    with no usable URL, or whose every mirror fails, is dropped."""
    out: list[Candidate] = []
    for hit in search_fn(query, limit=limit, concurrency=concurrency)[:limit]:
        urls = [u for u in hit.urls if index is None or index.can_download(u)]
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
