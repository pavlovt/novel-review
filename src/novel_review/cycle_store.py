"""Cycles in the database: turning an undecided book into the cycle it belongs to, keeping a cycle's
list of books current, and comparing books with cycles for duplicates (see `cycles` for the sites)."""
from __future__ import annotations

import logging
from collections.abc import Callable

from . import cycles, discovery, russian_sources, samlib
from .config import Config
from .dedup import check_duplicate, fetch_url, normalize_url
from .filters import Candidate
from .sources_index import host_of
from .state import State

log = logging.getLogger(__name__)
_HERE = ("approved", "inbox", "downloaded", "read")   # a single book you have, or that is on its way


def missing(parts: list[dict]) -> list[dict]:
    """The books of a cycle that have no file yet, without those you had before or do not want."""
    return [p for p in parts if not p["file_name"] and not p["own_id"] and not p["skip"]]


def untried(parts: list[dict]) -> list[dict]:
    """The missing books nobody has looked for yet: the ones that are new in the cycle."""
    return [p for p in missing(parts) if not p["note"]]


def _part_rows(cycle: cycles.Cycle) -> list[dict]:
    return [{"url": normalize_url(p.url), "source_url": p.url, "title": p.title,
             "author": p.author or cycle.author} for p in cycle.parts]


def _mark_own(state: State, cfg: Config, parts: list[dict]) -> None:
    """Set own_id on the books you already have as single ones, from this site or another."""
    singles = [n for n in state.novels_in_states(_HERE) if not n["cycle"]]
    by_url = {n["url"]: n for n in singles}
    decided = state.decided_pairs()
    for p in parts:
        own = by_url.get(p["url"])
        if own is None:
            me = Candidate(url=p["url"], title=p["title"], author=p["author"])
            # two volumes have nearly the same title: their numbers must agree
            same = [Candidate.from_row(n) for n in singles if samlib.title_score(p["title"], n["title"]) >= 90]
            v = check_duplicate(me, same, cfg.dedup, decided)
            own = by_url.get(normalize_url(v.match.url)) if v.kind == "duplicate" else None
        p["own_id"] = own["id"] if own else None


def _first_book(state: State, cfg: Config, part: dict, seed: Candidate, get: Callable) -> Candidate:
    """What is known of the cycle's first book: the cycle is judged by it."""
    if part["url"] == normalize_url(seed.url):
        return seed
    row = state.find_by_url(part["url"])
    if row is not None:
        return Candidate.from_row(row)
    site = cfg.sites.get(host_of(part["url"]))
    try:
        html = russian_sources._fetch_text(part["source_url"], host_of(part["url"]), get)
        found = discovery.LAYOUTS[site.adapter].parse_novel(html, part["source_url"])
        return found if found.title else seed
    except Exception as e:  # noqa: BLE001 - the book that led to the cycle describes it well enough
        log.warning("%s: the first book's page could not be read: %s", part["source_url"], e)
        return seed


def _create(state: State, cfg: Config, cycle: cycles.Cycle, parts: list[dict], seed: Candidate,
            get: Callable) -> int:
    first = _first_book(state, cfg, parts[0], seed, get)
    before = state.find_by_url(parts[0]["url"])
    nid = state.add_novel(
        url=normalize_url(cycle.url), site=seed.site, source_url=parts[0]["source_url"], title=cycle.title,
        author=cycle.author or first.author or seed.author, synopsis=first.synopsis or seed.synopsis,
        genres=list(dict.fromkeys([*first.genres, *seed.genres])),
        tags=list(dict.fromkeys([*first.tags, *seed.tags])), status=first.status or seed.status,
        rating=first.rating, rating_scale=first.rating_scale,
        votes=max(first.votes or 0, seed.votes or 0) or None, cycle_url="")
    state.set_cycle_parts(nid, parts)
    if all(p["own_id"] for p in parts):
        state.set_state(nid, "rejected", "you already have all books of this cycle")
    elif before and before["state"] in ("rejected", "discarded") \
            and (state.get_stage(before["id"], "dedup") or {}).get("verdict") != "reject":
        state.set_state(nid, "rejected", f"its first book was {before['state']} before: "
                                         f"{before['reason'] or 'no reason noted'}")
    return nid


def absorb(state: State, nid: int) -> None:
    """The undecided single books that are part of this cycle are decided with it from now on."""
    cycle = state.get_novel(nid)
    for p in state.cycle_parts(nid):
        row = state.find_by_url(p["url"])
        if row is None or row["state"] != "candidate" or row["id"] == nid:
            continue
        why = f"part of the cycle “{cycle['title']}” (#{nid})"
        state.drop_pending(row["id"])
        state.set_stage(row["id"], "dedup", "reject", why)
        state.set_state(row["id"], "rejected", f"{why}: book {p['number']}")
        if p["own_id"] == row["id"]:
            state.update_part(nid, p["url"], own_id=None)


def store(state: State, cfg: Config, cycle: cycles.Cycle, seed: Candidate, get: Callable | None = None) -> dict:
    """The row of this cycle, made when it is not stored yet; its list of books is brought up to date."""
    parts = _part_rows(cycle)
    row = state.cycle_of([p["url"] for p in parts]) or state.find_by_url(normalize_url(cycle.url))
    _mark_own(state, cfg, parts)
    if row is None:
        nid = _create(state, cfg, cycle, parts, seed, get or russian_sources.http_get)
    else:
        nid = row["id"]
        state.set_cycle_parts(nid, parts)
    absorb(state, nid)
    return state.get_novel(nid)


def group(state: State, cfg: Config, row: dict, get: Callable | None = None) -> dict | None:
    """The cycle an undecided book belongs to, stored; None for a book that stands alone. Raises
    when the site could not be read: the book must not be judged alone by mistake."""
    if row["cycle"] or host_of(row["url"]) not in cycles.SITES:
        return None
    known = state.cycle_of([row["url"]])
    if known is not None:
        absorb(state, known["id"])
        return state.get_novel(known["id"])
    try:
        cycle = cycles.find_cycle(fetch_url(row), row["cycle_url"], get)
    except russian_sources.BlockedError:
        raise
    except cycles.NoTextError as e:
        if row["url"] in {normalize_url(u) for u in e.books}:
            raise
        return None             # this book is not among the audiobooks: it stands alone
    except samlib.NoFreeCopy as e:   # the cycle's page is gone (404): the book stands alone
        log.info("%s: %s", row["url"], e)
        return None
    if cycle is None:
        state.set_cycle_url(row["id"], "")
        return None
    return store(state, cfg, cycle, Candidate.from_row(row), get)


def refresh(state: State, cfg: Config, nid: int, get: Callable | None = None) -> list[dict]:
    """Read the cycle's page again and store its list of books. Returns the books that are new."""
    row = state.get_novel(nid)
    parts = state.cycle_parts(nid)
    # litnet's cycle page cannot be read; the page of one of its books leads to the list
    url = parts[-1]["source_url"] if host_of(row["url"]) == "litnet.com" else "https://" + row["url"]
    found = _part_rows(cycles.fetch_cycle(url, get))
    _mark_own(state, cfg, found)
    new = state.set_cycle_parts(nid, found)
    absorb(state, nid)
    return new


def known_copies(state: State, row: dict, rows: list[dict]) -> tuple[list[Candidate], dict[str, dict]]:
    """What `row` is compared with for duplicates, and the row each of them stands for (by its
    normalised url). A cycle is compared with cycles: its first book often has the same title. A
    single book is compared with single books and with the books of the cycles."""
    known: list[Candidate] = []
    owner: dict[str, dict] = {}
    decided = state.decided_pairs()

    def add(c: Candidate, r: dict) -> None:
        known.append(c)
        owner[normalize_url(c.url)] = r

    for r in rows:
        if bool(r["cycle"]) == bool(row["cycle"]):
            add(Candidate.from_row(r), r)
        elif r["cycle"] and decided.get(frozenset((row["url"], r["url"]))) is not False:
            for p in state.cycle_parts(r["id"]):
                if not p["own_id"] and samlib.title_score(p["title"], row["title"]) > 0:
                    add(Candidate(url=p["url"], title=p["title"], author=p["author"] or r["author"]), r)
    return known, owner
