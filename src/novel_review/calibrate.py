"""Calibration (PLAN §3): run stages 4-5 on novels you have already judged, compare the AI with
your verdicts, and suggest accept_at / reject_at. Scores are kept in the state DB, so a re-run
only pays for entries not yet reviewed (use force=True after a prompt or model change)."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import yaml

from . import adding, heuristics, russian_sources
from .ai_review import AIError, Reviewer
from .config import Config
from .dedup import fetch_url, normalize_url
from .state import State


class CalibrationError(ValueError):
    pass


@dataclass
class Entry:
    url: str
    verdict: str          # good / bad
    category: str
    note: str = ""


@dataclass
class Result:
    entry: Entry
    title: str
    total: float | None   # final weighted score; None = could not be reviewed
    model: str = ""
    problem: str = ""     # e.g. rejected by text checks


def load_set(path, cfg: Config) -> list[Entry]:
    with open(path, encoding="utf8") as f:
        raw = yaml.safe_load(f) or {}
    entries, errors = [], []
    for i, e in enumerate(raw.get("novels") or [], 1):
        if not isinstance(e, dict) or not e.get("url"):
            errors.append(f"#{i}: needs a url")
            continue
        if e.get("verdict") not in ("good", "bad"):
            errors.append(f"#{i}: verdict must be good or bad")
        if e.get("category") not in cfg.categories:
            errors.append(f"#{i}: unknown category {e.get('category')!r}")
        entries.append(Entry(e["url"], e.get("verdict"), e.get("category"), e.get("note", "")))
    if errors:
        raise CalibrationError("; ".join(errors))
    return entries


def run_calibration(state: State, cfg: Config, entries: list[Entry], reviewer: Reviewer,
                    sample_fn: Callable = russian_sources.sample_russian, fetch: Callable | None = None,
                    hcfg: heuristics.HeuristicsConfig | None = None, force: bool = False
                    ) -> list[Result]:
    out = []
    lang = getattr(cfg, "language", "en")
    if hcfg is None and lang != "en":    # as pipeline.review_novel: English keeps the defaults
        hcfg = heuristics.HeuristicsConfig(language=lang)
    for e in entries:
        nid = state.find_by_url(normalize_url(e.url))
        nid = nid["id"] if nid else adding.queue_url(state, cfg, e.url, fetch)[0]
        row = state.get_novel(nid)
        scores = [s for s in state.get_scores(nid) if s["model"] in
                  (cfg.review.screen_model, cfg.review.borderline_model)]
        if scores and not force:
            last = scores[-1]
            out.append(Result(e, row["title"], last["total"], last["model"]))
            continue
        sm = cfg.review.sample
        _, chapters = sample_fn(fetch_url(row), first=sm.get("first", 3), last=sm.get("last", 1))
        texts = [c.text for c in chapters]
        h = heuristics.check_chapters(texts, hcfg)
        if not h.passed:
            state.set_stage(nid, "calibration_text", "reject", "; ".join(h.reasons))
            out.append(Result(e, row["title"], None, problem="text checks: " + "; ".join(h.reasons)))
            continue
        try:
            v = reviewer.review(row["title"], e.category, texts)
        except AIError as ex:
            out.append(Result(e, row["title"], None, problem=str(ex)))
            continue
        for model, r, total in v.results:
            state.add_score(nid, model, r.criteria(), total, r.reason)
        out.append(Result(e, row["title"], v.total, v.model))
    return out


def best_threshold(results: list[Result]) -> tuple[float, float] | None:
    """The accept_at that agrees with most of your verdicts, and that agreement (0-1)."""
    scored = [r for r in results if r.total is not None]
    if not scored:
        return None
    best = (0.0, -1.0)
    for t in sorted({r.total for r in scored}):
        hit = sum((r.total >= t) == (r.entry.verdict == "good") for r in scored)
        if hit / len(scored) > best[1]:
            best = (t, hit / len(scored))
    return best


def report(results: list[Result], cfg: Config) -> str:
    rv = cfg.review
    scored = [r for r in results if r.total is not None]
    lines = [f"{len(results)} novels, {len(scored)} scored, {len(results) - len(scored)} not reviewed"]

    def ai(r):  # what the pipeline would do at the current thresholds
        return "good" if r.total >= rv.accept_at else "bad" if r.total < rv.reject_at else "borderline"

    if scored:
        agree = sum(ai(r) == r.entry.verdict for r in scored)
        border = sum(ai(r) == "borderline" for r in scored)
        lines.append(f"At accept_at={rv.accept_at}, reject_at={rv.reject_at}: agree {agree}/"
                     f"{len(scored)}, borderline {border}")
        for want in ("good", "bad"):
            sub = [r for r in scored if r.entry.verdict == want]
            wrong = [r for r in sub if ai(r) not in (want, "borderline")]
            lines.append(f"  you said {want}: {len(sub)}, AI disagreed on {len(wrong)}")
        lines.append("Disagreements:")
        for r in scored:
            if ai(r) not in (r.entry.verdict, "borderline"):
                lines.append(f"  {r.title}: you {r.entry.verdict}, AI {r.total:.1f} ({r.model}) {r.entry.note}")
        b = best_threshold(results)
        if b:
            lines.append(f"Suggested accept_at ≈ {b[0]:.1f} (agrees with {b[1]:.0%} of your verdicts)")
    for r in results:
        if r.total is None:
            lines.append(f"Not reviewed: {r.title or r.entry.url}: {r.problem}")
    return "\n".join(lines)
