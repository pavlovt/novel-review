"""Stage 1 (metadata) and the free keyword half of stage 2."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .config import Config
from .dedup import normalize_url
from .sources_index import host_of


@dataclass
class Candidate:
    url: str
    title: str
    author: str | None = None
    alt_names: list[str] = field(default_factory=list)
    synopsis: str = ""
    genres: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    status: str | None = None           # completed / ongoing
    chapters: int | None = None
    rating: float | None = None
    votes: int | None = None
    rating_scale: float = 10            # 5 for freewebnovel
    last_update: datetime | None = None
    has_mtl: bool = False               # lncrawl index flag for the source
    site: str = ""
    cycle_url: str | None = None        # the cycle (series) its card links to; "": none, None: not known

    def __post_init__(self):
        self.site = self.site or host_of(self.url)

    @classmethod
    def from_row(cls, row: dict) -> Candidate:
        """Build from a state.py novel row."""
        last = row.get("last_update")
        return cls(
            url=row["url"], title=row["title"], author=row.get("author"),
            alt_names=row.get("alt_names", []), synopsis=row.get("synopsis") or "",
            genres=row.get("genres", []), tags=row.get("tags", []), status=row.get("status"),
            chapters=row.get("chapters"), rating=row.get("rating"), votes=row.get("votes"),
            rating_scale=row.get("rating_scale") or 10,
            last_update=datetime.fromisoformat(last) if last else None,
            has_mtl=bool(row.get("has_mtl")), site=row["site"], cycle_url=row.get("cycle_url"))


@dataclass
class FilterResult:
    passed: bool
    reasons: list[str] = field(default_factory=list)      # why it was rejected
    categories: list[str] = field(default_factory=list)   # matching categories, config order
    bayesian: float | None = None


def bayesian_rating(rating: float, votes: int, scale: float, site_mean: float,
                    prior: float) -> float:
    """(v*R + m*C) / (v + m) on a 0-10 scale; `rating` is on 0..scale."""
    r = rating * 10 / scale
    return (votes * r + prior * site_mean) / (votes + prior)


def _lower(items) -> set[str]:
    return {i.casefold() for i in items}


def _mentions(keyword: str, text: str) -> bool:
    """Whole-word, case-insensitive match ('space' does not hit 'workspace'). A keyword ending in
    '*' is a stem and also matches its endings: 'апокалипс*' hits 'апокалипсиса' (Russian
    inflects its words)."""
    if keyword.endswith("*") and len(keyword) > 1:
        return re.search(rf"(?<!\w){re.escape(keyword[:-1])}\w*", text, re.IGNORECASE) is not None
    return re.search(rf"(?<!\w){re.escape(keyword)}(?!\w)", text, re.IGNORECASE) is not None


def matching_categories(c: Candidate, cfg: Config) -> list[str]:
    """Categories whose genre list matches the novel's genres/tags, or whose keyword
    appears in the title or synopsis."""
    labels = _lower(c.genres) | _lower(c.tags)
    text = f"{c.title}\n{c.synopsis}"
    return [name for name, cat in cfg.categories.items()
            if labels & _lower(cat.genres) or any(_mentions(k, text) for k in cat.keywords)]


def uncovered_labels(cands, cfg: Config) -> list[dict]:
    """Genres and tags seen on `cands` that no category lists and no exclude rule names, most
    common first: {kind, label, novels, sites}. They are the candidates for new categories."""
    known = {g.lower() for c in cfg.categories.values() for g in c.genres}
    known |= _lower(cfg.exclude.genres)
    seen: dict[tuple[str, str], dict] = {}
    for c in cands:
        for kind, labels in (("genre", c.genres), ("tag", c.tags)):
            for label in dict.fromkeys(x.strip() for x in labels or [] if x and x.strip()):
                if label.lower() in known:
                    continue
                e = seen.setdefault((kind, label.lower()), {"kind": kind, "label": label,
                                                            "novels": 0, "sites": set()})
                e["novels"] += 1
                e["sites"].add(c.site)
    return sorted(seen.values(), key=lambda e: (-e["novels"], e["label"].lower()))


def _months_since(when: datetime, now: datetime) -> float:
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (now - when).days / 30.44


def stage1(c: Candidate, cfg: Config, site_means: dict[str, float] | None = None,
           now: datetime | None = None) -> FilterResult:
    """Free metadata filter. Unknown values (no rating, no chapter count, ...) do not reject."""
    now = now or datetime.now(timezone.utc)
    f, ex = cfg.filters, cfg.exclude
    why: list[str] = []

    cats = matching_categories(c, cfg)
    if not cats:
        why.append("no category matches by genre or keyword")

    blocked = _lower(c.genres) | _lower(c.tags)
    hit = sorted(blocked & _lower(ex.genres))
    if hit:
        why.append(f"excluded genre/tag: {', '.join(hit)}")
    if c.author and c.author.casefold() in _lower(ex.authors):
        why.append(f"excluded author: {c.author}")
    if normalize_url(c.url) in {normalize_url(u) for u in ex.urls}:
        why.append("excluded url")
    for pat in ex.title_regex:
        if re.search(pat, c.title, re.IGNORECASE):
            why.append(f"title matches exclusion regex {pat!r}")

    if c.chapters is not None and c.chapters < f.min_chapters:
        why.append(f"only {c.chapters} chapters (min {f.min_chapters})")
    if c.status and c.status not in f.status:
        why.append(f"status {c.status} not wanted")
    if (c.status == "ongoing" and f.max_months_since_update is not None and c.last_update
            and _months_since(c.last_update, now) > f.max_months_since_update):
        why.append(f"ongoing, not updated for over {f.max_months_since_update} months")
    if f.reject_mtl and c.has_mtl:
        why.append("source is flagged machine-translated")

    score = None
    if c.rating is not None and c.votes is not None:
        mean = (site_means or {}).get(c.site, f.default_site_mean)
        score = bayesian_rating(c.rating, c.votes, c.rating_scale, mean, f.vote_prior)

    # a genre's own minimum replaces the general one: it can raise the bar (comedies need more)
    # or lower it (comedies are fine from 6); with several such genres the strictest applies
    labels = _lower(c.genres) | _lower(c.tags)
    own = {g: need for g, need in f.min_rating_by_genre.items() if g.casefold() in labels}
    if score is not None and not own and score < f.min_bayesian_rating:
        why.append(f"Bayesian rating {score:.2f} below {f.min_bayesian_rating}")
    if own:
        need = max(own.values())
        if score is None or score < need:
            strictest = max(own, key=own.get)
            got = "no rating" if score is None else f"rating {score:.2f}"
            why.append(f"{strictest} needs a rating of {need}: {got}")

    return FilterResult(not why, why, cats, score)


def stage2_keywords(c: Candidate, cfg: Config) -> FilterResult:
    """Free keyword exclusions on title + synopsis (the AI rules come later)."""
    text = f"{c.title}\n{c.synopsis}"
    why = [f"excluded keyword: {k}" for k in cfg.exclude.keywords if _mentions(k, text)]
    return FilterResult(not why, why)
