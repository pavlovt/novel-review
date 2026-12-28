"""A site is gone: find its books on the other sites and fetch them from there."""
from __future__ import annotations

import logging
from collections.abc import Callable

from rapidfuzz import fuzz

from . import discovery
from .config import Config
from .dedup import check_duplicate, normalize_title, normalize_url, pick_preferred
from .filters import Candidate
from .sources_index import host_of
from .state import State

log = logging.getLogger(__name__)
HAVE_FILE = ("inbox", "downloaded", "read")


def books_of(state: State, host: str) -> list[dict]:
    """The books that still need `host`: accepted or read ones without a file, and favorites (their
    check for new chapters asks the site). Candidates are not here: other sites list them again."""
    favorites = {r[0] for r in state.db.execute("SELECT novel_id FROM favorites")}
    return [n for n in state.all_novels() if host_of(n["url"]) == host_of(host) and not n["cycle"]
            and (n["state"] in ("approved", "read") and not n["file_path"] or n["id"] in favorites)]


def find_copy(cfg: Config, row: dict, skip: set[str] | frozenset[str] = frozenset(),
              search: Callable = discovery.search, fetch: Callable = discovery.fetch_novel,
              decided=None, only: set[str] | None = None) -> Candidate | None:
    """The same book (title and author) on another enabled site, with at least 90% of its chapters:
    the copy on the site you prefer. None when no site has it."""
    me, best = Candidate.from_row(row), None
    for host, site in cfg.sites.items():
        if host_of(host) in skip or host_of(host) == host_of(row["url"]) or not site.adapter \
                or (only is not None and host_of(host) not in only):
            continue
        try:
            hits = search(host, site.adapter, me.title)
            near = [h for h in hits
                    if fuzz.ratio(normalize_title(h.title), normalize_title(me.title)) >= cfg.dedup.fuzzy_title_min]
            for hit in near[:3]:
                c = fetch(hit.url, site.adapter)
                if check_duplicate(c, [me], cfg.dedup, decided).kind != "duplicate":
                    continue
                if me.chapters and (c.chapters or 0) < 0.9 * me.chapters:
                    continue
                best = pick_preferred(best, c, cfg.sites) if best else c
                break
        except Exception as e:  # noqa: BLE001 - this site cannot help; the next one may
            log.warning("looking for %r on %s failed: %s", me.title, host, e)
    return best


def move(state: State, nid: int, c: Candidate) -> bool:
    """Point book `nid` at the copy `c`, keeping its reviews and its place. False when you already
    have the file of that copy. Another stored entry of that address takes the old one."""
    old, url = state.get_novel(nid), normalize_url(c.url)
    other = state.find_by_url(url)
    if other and other["id"] != nid and (other["file_path"] or other["state"] in HAVE_FILE):
        return False
    with state.db:
        if other and other["id"] != nid:
            state.db.execute("UPDATE novels SET url=? WHERE id=?", (f"moving:{nid}", other["id"]))
        state.db.execute("UPDATE novels SET url=?, source_url=?, site=?, chapters=COALESCE(?, chapters) WHERE id=?",
                         (url, c.url, c.site, c.chapters, nid))
        if other and other["id"] != nid:
            state.db.execute("UPDATE novels SET url=?, source_url=?, site=? WHERE id=?",
                             (old["url"], old["source_url"], old["site"], other["id"]))
    state.clear_stages(nid, ["error"])   # the failures were the old site's
    log.info("#%s %s: moved from %s to %s", nid, old["title"], old["url"], url)
    return True


def redirect(state: State, cfg: Config, row: dict, find: Callable | None = None, **kw) -> tuple[bool, str]:
    """Find another source for one book and use it. (moved, what happened)."""
    c = (find or find_copy)(cfg, row, decided=state.decided_pairs(), **kw)
    if c is None:
        return False, f"“{row['title']}”: no other site of yours has it"
    if not move(state, row["id"], c):
        return False, f"“{row['title']}”: you already have it from {c.site}"
    return True, f"“{row['title']}”: now from {c.site} ({c.chapters or '?'} chapters)"
