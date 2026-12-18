"""Queue one novel URL (shared by the `add` command and the web Add-URL screen)."""
from __future__ import annotations

from . import discovery
from .dedup import normalize_url
from .sources_index import host_of
from .state import State

_FIELDS = ("title", "author", "alt_names", "synopsis", "genres", "tags", "status", "chapters",
           "rating", "votes", "rating_scale", "last_update", "has_mtl")


def store(state: State, c) -> int:
    """Insert a discovered novel, or refresh the metadata of one that is still a candidate."""
    fields = {k: getattr(c, k) for k in _FIELDS}
    nid = state.add_novel(url=normalize_url(c.url), site=c.site, source_url=c.url, **fields)
    state.refresh_candidate(nid, source_url=c.url, **fields)
    return nid


def adapter_for(cfg, url: str) -> str | None:
    site = cfg.sites.get(host_of(url))
    return site.adapter if site else None


def fetch_candidate(cfg, url: str):
    """Metadata for a URL: our adapter if the site has one, else the lncrawl CLI."""
    adapter = adapter_for(cfg, url)
    if adapter:
        return discovery.fetch_novel(url, adapter)
    from . import engine
    i = engine.info(url)
    return discovery.Candidate(url=url, title=i.title, author=i.authors or None,
                               synopsis=i.synopsis, tags=i.tags, chapters=i.chapter_count or None,
                               has_mtl=i.mtl)


def queue_url(state: State, cfg, url: str, fetch=None):
    """Fetch metadata (fetch(cfg, url) -> Candidate) and store it. Returns (id, candidate)."""
    c = (fetch or fetch_candidate)(cfg, url)
    return store(state, c), c
