"""Runs stages 1-5 for one stored novel and records every decision in the state DB.
Library code: no CLI or HTTP here. Stage 6 (full download) comes in phase 5."""
from __future__ import annotations

from collections.abc import Callable

from . import engine, heuristics
from .ai_review import AIError, Reviewer
from .config import Config
from .dedup import fetch_url
from .filters import Candidate, stage1, stage2_keywords
from .state import State


def _reject(state: State, nid: int, stage: str, reasons: list[str], data: dict | None = None) -> str:
    why = "; ".join(reasons)
    state.set_stage(nid, stage, "reject", why, data)
    state.set_state(nid, "rejected", f"{stage}: {why}")
    return "rejected"


def review_novel(state: State, nid: int, category: str, cfg: Config, reviewer: Reviewer,
                 sample_fn: Callable = engine.sample,
                 hcfg: heuristics.HeuristicsConfig | None = None) -> str:
    """Returns the novel's resulting state: rejected, approved, or candidate (AI unavailable;
    nothing is decided, so a later run retries)."""
    row = state.get_novel(nid)
    c = Candidate.from_row(row)

    r1 = stage1(c, cfg)
    if not r1.passed:
        return _reject(state, nid, "stage1", r1.reasons)
    state.set_stage(nid, "stage1", "pass")

    r2 = stage2_keywords(c, cfg)
    if not r2.passed:
        return _reject(state, nid, "stage2_keywords", r2.reasons)

    try:
        s = reviewer.screen(c.title, c.synopsis, category)
    except AIError as e:
        state.set_stage(nid, "stage2_ai", "hold", str(e))
        return "candidate"
    data = s.model_dump()
    if s.exclusions_hit or (not s.fits_category and not s.unsure):
        why = s.exclusions_hit or [f"does not fit {category}"]
        return _reject(state, nid, "stage2_ai", [*why, s.reason], data)
    state.set_stage(nid, "stage2_ai", "pass", s.reason, data)

    sm = cfg.review.sample
    meta, chapters = sample_fn(fetch_url(row), first=sm.get("first", 3), last=sm.get("last", 1))
    if cfg.filters.reject_mtl and getattr(meta, "mtl", False):
        return _reject(state, nid, "stage4", ["source is flagged machine-translated by lncrawl"])
    texts = [ch.text for ch in chapters]
    h = heuristics.check_chapters(texts, hcfg)
    if not h.passed:
        return _reject(state, nid, "stage4", h.reasons, {"metrics": h.metrics})
    state.set_stage(nid, "stage4", "pass", data={"metrics": h.metrics})

    try:
        v = reviewer.review(c.title, category, texts)
    except AIError as e:
        state.set_stage(nid, "stage5", "hold", str(e))
        return "candidate"
    for model, r, total in v.results:
        state.add_score(nid, model, r.criteria(), total, r.reason)
    state.set_stage(nid, "stage5", "pass" if v.decision == "accept" else "reject", v.reason,
                    {"total": v.total, "model": v.model})
    if v.decision == "accept":
        state.set_state(nid, "approved", f"AI {v.total:.1f} ({v.model})")
        return "approved"
    state.set_state(nid, "rejected", f"stage5: {v.reason}")
    return "rejected"
