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

_STAGE_ORDER = ("stage1", "stage2_keywords", "stage2_ai", "stage4", "stage5")


NOT_REVIEWED = "not reviewed by AI (no API key): for you to judge"


def _reject(state: State, nid: int, stage: str, reasons: list[str], data: dict | None = None) -> str:
    why = "; ".join(reasons)
    state.set_stage(nid, stage, "reject", why, data)
    if stage in _STAGE_ORDER:
        state.clear_stages(nid, list(_STAGE_ORDER[_STAGE_ORDER.index(stage) + 1:]))
    state.drop_pending(nid)
    state.set_state(nid, "rejected", f"{stage}: {why}")
    return "rejected"


def _stage5_data(v: Verdict) -> dict:
    """What the stage 5 row keeps: the score, the deciding model and its red flags (shown, never
    a reason to reject on their own: the score already reflects them)."""
    flags = list(v.results[-1][1].red_flags) if v.results else []
    return {"total": v.total, "model": v.model, "red_flags": flags}


def review_novel(state: State, nid: int, category: str, cfg: Config, reviewer: Reviewer,
                 sample_fn: Callable = engine.sample,
                 hcfg: heuristics.HeuristicsConfig | None = None, defer: bool = False,
                 on_stage: Callable[[str], None] | None = None) -> str:
    """Returns the novel's resulting state: rejected, approved, or candidate (AI unavailable;
    nothing is decided, so a later run retries). With `defer`, a borderline novel is queued for
    the Opus batch and the result is "pending": it stays a candidate until the answer is applied.
    Without an API key (`reviewer.available` is False) the AI stages are skipped, and a novel that
    passes the other checks is approved for download, for you to judge."""
    ai = getattr(reviewer, "available", True)
    row = state.get_novel(nid)
    c = Candidate.from_row(row)
    lang = getattr(cfg, "language", "en")
    if hcfg is None and lang != "en":    # English keeps the defaults it always had
        hcfg = heuristics.HeuristicsConfig(language=lang)

    if on_stage:
        on_stage("Metadata filter")
    r1 = stage1(c, cfg, site_means=state.site_means())
    if not r1.passed:
        return _reject(state, nid, "stage1", r1.reasons)
    state.set_stage(nid, "stage1", "pass")

    if on_stage:
        on_stage("Keyword screen")
    r2 = stage2_keywords(c, cfg)
    if not r2.passed:
        return _reject(state, nid, "stage2_keywords", r2.reasons)

    passed = state.get_stage(nid, "stage2_ai")
    if ai and not (passed and passed["verdict"] == "pass"):  # a retry after a hold keeps the earlier pass
        if on_stage:
            on_stage("AI synopsis screen")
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
    first, last = sm.get("first", 3), sm.get("last", 1)
    passed4, stored = state.get_stage(nid, "stage4"), state.samples(nid)
    # a book with fewer chapters than the sample asks for has them all: what was asked for is noted
    whole = bool(passed4 and stored) and passed4["data"].get("asked") == [first, last]
    if passed4 and passed4["verdict"] == "pass" and (len(stored) == first + last or whole):
        # a retry after a stage 5 hold: the sample passed its checks already, so reuse it
        texts = [s["text"] for s in stored]
    else:
        if on_stage:
            on_stage("Fetching sample chapters")
        meta, chapters = sample_fn(fetch_url(row), first=first, last=last)
        # kept whatever the verdict, so a rejected book's chapters can be read later
        state.save_samples(nid, [(getattr(ch, "serial", i), getattr(ch, "title", ""), ch.text)
                                 for i, ch in enumerate(chapters, 1)])
        if cfg.filters.reject_mtl and getattr(meta, "mtl", False):
            return _reject(state, nid, "stage4", ["source is flagged machine-translated by lncrawl"])
        texts = [ch.text for ch in chapters]
        if on_stage:
            on_stage("Text checks")
        h = heuristics.check_chapters(texts, hcfg)
        if not h.passed:
            return _reject(state, nid, "stage4", h.reasons, {"metrics": h.metrics})
        state.set_stage(nid, "stage4", "pass", data={"metrics": h.metrics, "asked": [first, last]})

    if not ai:
        state.set_stage(nid, "stage5", "hold", NOT_REVIEWED)
        state.set_state(nid, "approved", NOT_REVIEWED)
        return "approved"

    if on_stage:
        on_stage("AI review")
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
                    _stage5_data(v))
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
        state.set_stage(nid, "stage5", "hold", f"Second-opinion batch review failed: {outcome}")
        return "dropped"
    for model, r, total in outcome.results:
        state.add_score(nid, model, r.criteria(), total, r.reason)
    state.drop_pending(nid)
    accepted = outcome.decision == "accept"
    state.set_stage(nid, "stage5", "pass" if accepted else "reject", outcome.reason,
                    _stage5_data(outcome))
    novel = state.get_novel(nid)
    if novel and novel["state"] == "candidate":
        if accepted:
            state.set_state(nid, "approved", f"AI {outcome.total:.1f} ({outcome.model}, batch)")
        else:
            state.set_state(nid, "rejected", f"stage5: {outcome.reason}")
    return outcome.decision
