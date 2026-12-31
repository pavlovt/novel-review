"""Duplicate detection (PLAN 3b). Candidates are duck-typed: they need url, title, author,
alt_names, synopsis, site and chapters (see filters.Candidate)."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit

from rapidfuzz import fuzz

from . import volumes
from .config import Dedup, Site
from .sources_index import host_of

_TRACKING = {"fbclid", "gclid", "ref", "source"}   # plus anything starting with utm_
_ARTICLES = {"a", "an", "the"}
SYNOPSIS_SAME = 90


def normalize_url(url: str) -> str:
    """Drop scheme, www., fragment, trailing slash and tracking params; lower-case the host."""
    parts = urlsplit(url.strip() if "://" in url else "//" + url.strip())
    query = [(k, v) for k, v in parse_qsl(parts.query)
             if k.lower() not in _TRACKING and not k.lower().startswith("utm_")]
    path = parts.path.rstrip("/")
    q = "?" + urlencode(query) if query else ""
    return f"{host_of(url)}{path}{q}"


def fetch_url(row: dict) -> str:
    """The url to give lncrawl for a stored novel: as discovered, else the stored (scheme-less
    normalised) url with https:// put back."""
    url = row.get("source_url") or row["url"]
    return url if "://" in url else "https://" + url


def normalize_title(title: str) -> str:
    """Lower case, no bracketed notes, punctuation or leading articles; CJK kept."""
    t = unicodedata.normalize("NFKC", title).casefold().replace("'", "").replace("\u2019", "")
    t = re.sub(r"[\(\[（【][^)\]）】]*[\)\]）】]", " ", t)
    words = re.sub(r"[^\w\s]|_", " ", t).split()
    while words and words[0] in _ARTICLES:
        words.pop(0)
    return " ".join(words)


def split_authors(author: str | None) -> set[str]:
    """Author names, Latin and CJK alike, split on , ; / & and ' and '."""
    if not author:
        return set()
    names = re.split(r"[,;/&、]|\band\b", unicodedata.normalize("NFKC", author).casefold())
    return {" ".join(re.sub(r"[^\w\s]|_", " ", n).split()) for n in names} - {""}


def title_key(title: str, author: str | None) -> str:
    return normalize_title(title) + "|" + " ".join(sorted(split_authors(author)))


# What sites put in the "alternative names" field when a novel has none (novelfull: "N/A").
_NO_NAME = {"n a", "na", "none", "null", "nil", "unknown", "no", "tba", "tbd"}


def _titles(c) -> list[tuple[str, str]]:
    """The title and the alternative names, each as written and normalised, minus placeholders:
    two novels that both show "N/A" are not the same novel."""
    alts = (x for x in c.alt_names or [] if normalize_title(x) not in _NO_NAME)
    return [(x, t) for x in (c.title, *alts) if (t := normalize_title(x))]


def _title_score(a, b, any_volume: bool = False) -> float:
    """How alike the closest two names are. Names of different volumes are left out unless
    `any_volume`: their numbers are read as written, brackets included."""
    return max((fuzz.token_sort_ratio(volumes.key(x), volumes.key(y))
                for raw_x, x in _titles(a) for raw_y, y in _titles(b)
                if any_volume or volumes.same(raw_x, raw_y)), default=0)


def _same_author(a, b) -> bool:
    na, nb = split_authors(a.author), split_authors(b.author)
    return any(x == y or fuzz.ratio(x, y) >= 90 for x in na for y in nb)


@dataclass
class Verdict:
    kind: str                # 'new', 'duplicate' or 'uncertain'
    match: object = None     # the known novel it matched
    score: float = 0.0
    reason: str = ""


def check_duplicate(cand, known, cfg: Dedup,
                    decided: dict[frozenset[str], bool] | None = None) -> Verdict:
    """Compare a candidate with every known novel; the strongest verdict wins.

    `decided` holds your earlier same/different answers keyed by the two normalised urls.
    """
    decided = decided or {}
    curl = normalize_url(cand.url)
    best = Verdict("new")
    for k in known:
        kurl = normalize_url(k.url)
        if kurl == curl:
            return Verdict("duplicate", k, 100, "same URL")
        answer = decided.get(frozenset((curl, kurl)))
        if answer is True:
            return Verdict("duplicate", k, 100, "you marked these as the same book")
        if answer is False:
            continue
        score = _title_score(cand, k)
        if score < cfg.ask_from <= _title_score(cand, k, any_volume=True):
            continue   # another volume of it
        same_author = _same_author(cand, k)
        if score >= 100 and same_author and title_key(cand.title, cand.author) == title_key(
                k.title, k.author):
            v = Verdict("duplicate", k, score, "same title and author")
        elif score >= cfg.fuzzy_title_min and same_author:
            v = Verdict("duplicate", k, score, f"similar title ({score:.0f}) and same author")
        elif score >= cfg.ask_from:
            why = "same author" if same_author else "different or missing author"
            v = Verdict("uncertain", k, score, f"similar title ({score:.0f}), {why}")
        elif (cand.synopsis and k.synopsis
              and fuzz.ratio(cand.synopsis[:400], k.synopsis[:400]) >= SYNOPSIS_SAME):
            v = Verdict("uncertain", k, score, "similar synopsis")
        else:
            continue
        if (v.kind == "duplicate", v.score) > (best.kind == "duplicate", best.score):
            best = v
    return best


def _rank(c, sites: dict[str, Site]) -> int:
    site = sites.get(host_of(c.url))
    return site.preferred if site and site.preferred is not None else 10**6


def pick_balanced(a, b, load: dict[str, int], sites: dict[str, Site]):
    """Of two copies of one novel: the one on the site we hold fewer books from, so downloads
    spread evenly over the sites. A copy with under 90% of the other's chapters never wins
    (it would be a cut-off copy); equal load falls back to `pick_preferred`."""
    ca, cb = a.chapters or 0, b.chapters or 0
    if ca and cb and ca < 0.9 * cb:
        return b
    if ca and cb and cb < 0.9 * ca:
        return a
    la, lb = load.get(host_of(a.url), 0), load.get(host_of(b.url), 0)
    if la != lb:
        return a if la < lb else b
    return pick_preferred(a, b, sites)


def pick_preferred(a, b, sites: dict[str, Site]):
    """Of two copies of one novel: best `preferred` rank, then more chapters, then a."""
    ra, rb = _rank(a, sites), _rank(b, sites)
    if ra != rb:
        return a if ra < rb else b
    return b if (b.chapters or 0) > (a.chapters or 0) else a
