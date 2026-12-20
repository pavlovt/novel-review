"""Compare a free OpenRouter model with the stored Haiku synopsis screens.

Every novel the pipeline already screened has its stage 2 answer in the state DB. This sends the
same title and synopsis to the free model and counts where the two agree. Nothing is written to
the DB, and Anthropic is never called: the stored answers are the reference.

A "reject" is a screen that lists exclusion rules, which is the only thing that stops a novel
at stage 2 (see pipeline.review_novel)."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .config import Config
from .filters import Candidate, matching_categories
from .openrouter import OpenRouterError, OpenRouterUnavailable
from .runner import novel_language
from .state import State


@dataclass
class Pair:
    title: str
    category: str
    haiku_reject: bool
    haiku_hits: list[str]
    free_reject: bool | None = None      # None: the free model gave no answer
    free_hits: list[str] | None = None
    free_unsure: bool = False
    problem: str = ""


def _current_hits(hits: list[str], rules: list[str]) -> list[str]:
    """The stored hits that name a rule still in force; a rule you have since dropped is not one."""
    low = [r.lower().strip() for r in rules]
    return [h for h in hits if any(h.lower().strip() in r or r in h.lower() for r in low)]


def stored_screens(state: State, cfg: Config, limit: int, category: str | None = None
                   ) -> list[tuple[dict, str, dict]]:
    """(novel row, category, stored screen data) for novels screened by Claude. Rejections are
    rare (a few in a hundred), so every one of them is taken first and the newest passes fill the
    rest up to `limit`: the same sample every time, so models can be compared with each other.
    Screens made by a free model earlier are left out: they are not the reference. A rejection
    that rested only on a rule you have since removed is left out too, and removed rules are
    dropped from the other hits, so the reference follows today's rules."""
    user_rules = [(scope, text) for scope, text, chapters_only in state.active_rules() if not chapters_only]
    rejects, passes = [], []
    for nid, rows in sorted(state.stage_rows_by_novel().items(), reverse=True):
        row = next((r for r in rows if r["stage"] == "stage2_ai" and r["verdict"] in ("pass", "reject")
                    and "exclusions_hit" in r["data"]), None)
        if row is None or not str(row["data"].get("model", "claude")).startswith("claude"):
            continue
        novel = state.get_novel(nid)
        if not novel or not (novel.get("synopsis") or "").strip():
            continue
        if novel_language(novel, [cfg]) != getattr(cfg, "language", "en"):
            continue                # the other language's books: this config never screens them
        cats = matching_categories(Candidate.from_row(novel), cfg)
        cat = category if category in cfg.categories else (cats or [next(iter(cfg.categories))])[0]
        data = dict(row["data"])
        if data["exclusions_hit"]:
            rules = [*cfg.exclude.rules, *(t for scope, t in user_rules if scope in ("all", cat))]
            data["exclusions_hit"] = _current_hits(data["exclusions_hit"], rules)
            if not data["exclusions_hit"]:
                continue            # it was rejected under a rule that no longer exists
        (rejects if data["exclusions_hit"] else passes).append((novel, cat, data))
    rejects = rejects[:limit]
    return rejects + passes[:max(limit - len(rejects), 0)]


def compare(state: State, cfg: Config, screen_free: Callable, limit: int = 50,
            category: str | None = None, progress: Callable[[int, int], None] | None = None
            ) -> list[Pair]:
    """Run the free screen over the stored ones. `screen_free(title, synopsis, category)` returns
    a ScreenResult and may raise OpenRouterError; an unavailable service stops the comparison."""
    items = stored_screens(state, cfg, limit, category)
    pairs = []
    for i, (novel, cat, data) in enumerate(items, 1):
        hits = list(data.get("exclusions_hit") or [])      # already limited to current rules
        p = Pair(novel["title"], cat, bool(hits), hits)
        try:
            r = screen_free(novel["title"], novel["synopsis"], cat)
            p.free_reject, p.free_hits, p.free_unsure = bool(r.exclusions_hit), list(r.exclusions_hit), r.unsure
        except OpenRouterUnavailable as e:
            p.problem = str(e)
            pairs.append(p)
            break
        except OpenRouterError as e:
            p.problem = str(e)
        pairs.append(p)
        if progress:
            progress(i, len(items))
    return pairs


def report(pairs: list[Pair], model: str) -> str:
    done = [p for p in pairs if p.free_reject is not None]
    lines = [(f"{model} against the stored Haiku screens: {len(pairs)} novels, {len(done)} answered, "
              f"{len(pairs) - len(done)} without an answer")]
    if not done:
        lines += [f"  {p.title}: {p.problem}" for p in pairs if p.problem][:5]
        return "\n".join(lines)
    same = sum(p.free_reject == p.haiku_reject for p in done)
    lost = [p for p in done if p.free_reject and not p.haiku_reject]     # a book that would be lost
    wasted = [p for p in done if not p.free_reject and p.haiku_reject]   # a review that is wasted
    lines += [
        f"Same decision on {same}/{len(done)} ({same / len(done):.0%})",
        (f"Haiku rejected {sum(p.haiku_reject for p in done)}, {model} rejected "
         f"{sum(bool(p.free_reject) for p in done)}; {model} unsure on {sum(p.free_unsure for p in done)}"),
        f"Rejected only by {model} (a book Haiku let through would be lost): {len(lost)}",
        f"Rejected only by Haiku (the book goes on to a paid review): {len(wasted)}",
    ]
    for label, group in (("Only the free model rejected", lost), ("Only Haiku rejected", wasted)):
        for p in group[:10]:
            now = "; ".join(p.free_hits if p.free_reject else p.haiku_hits)
            lines.append(f"  {label}: {p.title} [{p.category}] - {now}")
    for p in pairs:
        if p.problem and p.free_reject is None:
            lines.append(f"  No answer: {p.title}: {p.problem}")
    return "\n".join(lines)
