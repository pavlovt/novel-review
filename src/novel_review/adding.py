"""Queue one novel URL (shared by the `add` command and the web Add-URL screen)."""
from __future__ import annotations

from . import cycles, discovery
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
    if c.cycle_url is not None:
        state.set_cycle_url(nid, c.cycle_url)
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
    """Fetch metadata (fetch(cfg, url) -> Candidate) and store it. Returns (id, candidate). The page
    of a cycle (see `cycles`) queues the whole cycle."""
    fetch = fetch or fetch_candidate
    if cycles.is_cycle_url(url):
        from . import cycle_store
        cycle = cycles.fetch_cycle(url)
        first = fetch(cfg, cycle.parts[0].url)
        if len(cycle.parts) == 1:
            return store(state, first), first
        row = cycle_store.store(state, cfg, cycle, first)
        return row["id"], discovery.Candidate.from_row(row)
    c = fetch(cfg, url)
    return store(state, c), c
