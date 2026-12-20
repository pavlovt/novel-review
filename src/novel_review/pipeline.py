"""Runs stages 1-5 for one stored novel and records every decision in the state DB.
Library code: no CLI or HTTP here. Stage 6 (full download) is in the runner."""
from __future__ import annotations

from collections.abc import Callable

from . import engine, heuristics
from .ai_review import AIError, Reviewer, Verdict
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
                 hcfg: heuristics.HeuristicsConfig | None = None, defer: bool = False) -> str:
    """Returns the novel's resulting state: rejected, approved, or candidate (AI unavailable;
    nothing is decided, so a later run retries). With `defer`, a borderline novel is queued for
    the Opus batch and the result is "pending": it stays a candidate until the answer is applied."""
    row = state.get_novel(nid)
    c = Candidate.from_row(row)
    lang = getattr(cfg, "language", "en")
    if hcfg is None and lang != "en":    # English keeps the defaults it always had
        hcfg = heuristics.HeuristicsConfig(language=lang)

    r1 = stage1(c, cfg, site_means=state.site_means())
    if not r1.passed:
        return _reject(state, nid, "stage1", r1.reasons)
    state.set_stage(nid, "stage1", "pass")

    r2 = stage2_keywords(c, cfg)
    if not r2.passed:
        return _reject(state, nid, "stage2_keywords", r2.reasons)

    passed = state.get_stage(nid, "stage2_ai")
    if not (passed and passed["verdict"] == "pass"):  # a retry after a hold keeps the earlier pass
        try:
            s = reviewer.screen(c.title, c.synopsis, category)
        except AIError as e:
            state.set_stage(nid, "stage2_ai", "hold", str(e))
            return "candidate"
        data = {**s.model_dump(), "model": s.screened_by}
        if s.exclusions_hit:   # not fitting the category is no reason to reject: a good book is welcome anyway
            return _reject(state, nid, "stage2_ai", [*s.exclusions_hit, s.reason], data)
        state.set_stage(nid, "stage2_ai", "pass", s.reason, data)

    sm = cfg.review.sample
    meta, chapters = sample_fn(fetch_url(row), first=sm.get("first", 3), last=sm.get("last", 1))
    # kept whatever the verdict, so a rejected book's chapters can be read later
    state.save_samples(nid, [(getattr(ch, "serial", i), getattr(ch, "title", ""), ch.text)
                             for i, ch in enumerate(chapters, 1)])
    if cfg.filters.reject_mtl and getattr(meta, "mtl", False):
        return _reject(state, nid, "stage4", ["source is flagged machine-translated by lncrawl"])
    texts = [ch.text for ch in chapters]
    h = heuristics.check_chapters(texts, hcfg)
    if not h.passed:
        return _reject(state, nid, "stage4", h.reasons, {"metrics": h.metrics})
    state.set_stage(nid, "stage4", "pass", data={"metrics": h.metrics})

    try:
        v = reviewer.review(c.title, category, texts, defer=defer)
    except AIError as e:
        state.set_stage(nid, "stage5", "hold", str(e))
        return "candidate"
    for model, r, total in v.results:
        state.add_score(nid, model, r.criteria(), total, r.reason)
    if v.decision == "pending":
        state.set_stage(nid, "stage5", "hold", v.reason, {"total": v.total, "model": v.model})
        state.add_pending(nid, v.prompt)
        return "pending"
    state.set_stage(nid, "stage5", "pass" if v.decision == "accept" else "reject", v.reason,
                    {"total": v.total, "model": v.model})
    if v.decision == "accept":
        state.set_state(nid, "approved", f"AI {v.total:.1f} ({v.model})")
        return "approved"
    state.set_state(nid, "rejected", f"stage5: {v.reason}")
    return "rejected"


MAX_BATCH_ATTEMPTS = 3


def apply_batch_answer(state: State, nid: int, outcome: Verdict | str) -> str:
    """Apply one Opus batch answer to a novel that was waiting for it. `outcome` is a Verdict, or
    a reason string when the entry gave no usable answer: it goes into the next batch, and after
    MAX_BATCH_ATTEMPTS failures it is dropped and the stage is left on hold. A novel you decided
    yourself in the meantime keeps your decision; the score is still recorded."""
    if isinstance(outcome, str):
        if state.retry_pending(nid, MAX_BATCH_ATTEMPTS):
            return "retry"
        state.set_stage(nid, "stage5", "hold", f"Opus batch review failed: {outcome}")
        return "dropped"
    for model, r, total in outcome.results:
        state.add_score(nid, model, r.criteria(), total, r.reason)
    state.drop_pending(nid)
    accepted = outcome.decision == "accept"
    state.set_stage(nid, "stage5", "pass" if accepted else "reject", outcome.reason,
                    {"total": outcome.total, "model": outcome.model})
    novel = state.get_novel(nid)
    if novel and novel["state"] == "candidate":
        if accepted:
            state.set_state(nid, "approved", f"AI {outcome.total:.1f} ({outcome.model}, batch)")
        else:
            state.set_state(nid, "rejected", f"stage5: {outcome.reason}")
    return outcome.decision
