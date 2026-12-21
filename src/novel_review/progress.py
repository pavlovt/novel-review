"""The current state of a run, read-only: which books were accepted or rejected and why, their AI
scores, and how far each download has got.

Used by the dashboard (live) and by ``novel-review progress``. It only reads, so it works on a run
that another process is executing. Download progress comes from lncrawl's own database, which
lists every chapter of every book it has seen with a done flag.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from .dedup import fetch_url
from .state import State

ACCEPTED = ("approved", "downloaded", "inbox")
SAMPLE_CHAPTERS = 4   # the review's sample (3 first, 1 recent) is cached by lncrawl: not yet a download


def lncrawl_db_path() -> Path | None:
    """lncrawl's sqlite database (NOVEL_REVIEW_LNCRAWL_DB overrides the usual places)."""
    env = os.environ.get("NOVEL_REVIEW_LNCRAWL_DB")
    home = Path.home()
    places = [Path(env)] if env else [
        Path(os.environ.get("APPDATA", "")) / "lncrawl" / "sqlite.db",
        home / ".local" / "share" / "lncrawl" / "sqlite.db",
        home / "Library" / "Application Support" / "lncrawl" / "sqlite.db",
    ]
    return next((p for p in places if p.name and p.is_file()), None)


def chapter_progress(urls: list[str], db_path: Path | None = None) -> dict[str, tuple[int, int]]:
    """{url: (chapters done, chapters listed)} for the urls lncrawl knows. Empty when lncrawl's
    database is missing or busy: progress is then simply not shown."""
    path = db_path or lncrawl_db_path()
    if not urls or path is None:
        return {}
    try:
        db = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=3)
        try:
            marks = ",".join("?" * len(urls))
            rows = db.execute(
                "SELECT n.url, COUNT(c.id), COALESCE(SUM(c.is_done), 0) FROM novels n "
                f"JOIN chapters c ON c.novel_id = n.id WHERE n.url IN ({marks}) GROUP BY n.id",
                urls).fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return {}
    return {u: (int(done), int(total)) for u, total, done in rows}


def _score(state: State, nid: int) -> tuple[float | None, str]:
    scores = state.get_scores(nid)
    return (scores[-1]["total"], scores[-1]["model"]) if scores else (None, "")


def snapshot(state: State, run_id: int | None = None, lncrawl_db: Path | None = None,
             language: str | None = None, cfgs=()) -> dict:
    """Everything the live view shows, for one run: the latest by default, or the latest of one
    `language`. Only books of the run's own language are listed (an English and a Russian run can
    be going at once, and each has its own queue)."""
    from . import library, runner
    if run_id is None:
        for (rid,) in state.db.execute("SELECT id FROM runs ORDER BY id DESC"):
            if language is None or runner.run_language(state, rid, cfgs) == language:
                run_id = rid
                break
    run = state.get_run(run_id) if run_id else None
    out = {"run": run, "quotas": state.quota_status(run_id) if run else {},
           "accepted": [], "rejected": [], "reviewed": 0}
    if not run:
        return out
    lang = runner.run_language(state, run_id, cfgs)
    # a finished run lists only what changed while it ran, not later hand actions (undo, dismiss);
    # timestamps are fixed-width UTC ISO strings, so they compare correctly as text
    if run["finished"]:
        novels = state.db.execute(
            "SELECT * FROM novels WHERE (state = 'approved' AND updated <= ?) OR (updated >= ? AND "
            "updated <= ? AND state IN ('downloaded','inbox','rejected')) ORDER BY updated",
            (run["finished"], run["started"], run["finished"]))
    else:
        novels = state.db.execute(
            "SELECT * FROM novels WHERE state = 'approved' OR (updated >= ? AND state IN "
            "('downloaded','inbox','rejected')) ORDER BY updated", (run["started"],))
    accepted, rejected = [], []
    for r in novels:
        n = dict(r)
        if library.book_language(state, n, cfgs) != lang:   # the one rule: batch first, then the site
            continue
        score, model = _score(state, n["id"])
        item = {"id": n["id"], "title": n["title"], "site": n["site"], "score": score,
                "model": model, "reason": n["reason"] or "", "state": n["state"],
                "chapters": n["chapters"], "url": fetch_url(n), "progress": None,
                "carried": n["updated"] < run["started"],   # approved by an earlier run, downloaded now
                # accepted, but no free copy exists: the file is yours to fetch
                "manual": n["state"] == "approved" and not n["file_path"]
                          and state.get_stage(n["id"], "manual") is not None}
        if n["state"] == "rejected":
            stage = state.db.execute(
                "SELECT stage FROM stage_results WHERE novel_id=? AND verdict='reject' "
                "ORDER BY ts DESC LIMIT 1", (n["id"],)).fetchone()
            item["stage"] = stage["stage"] if stage else ""
            rejected.append(item)
        else:
            accepted.append(item)
    # books of earlier runs that wait for you on the manual list are not this run's news: /manual has them
    accepted = [a for a in accepted if not (a["manual"] and a["carried"])]
    waiting = [a for a in accepted if a["state"] == "approved" and not a["manual"]]
    found = chapter_progress([a["url"] for a in waiting], lncrawl_db)
    for a in waiting:
        done, total = found.get(a["url"], (0, a["chapters"] or 0))
        a["progress"] = {"done": done, "total": total,
                         "started": a["url"] in found and done > SAMPLE_CHAPTERS,
                         "pct": round(100 * done / total, 1) if total else 0.0}
    out.update(accepted=accepted, rejected=rejected,
               reviewed=sum(not a["carried"] for a in accepted) + len(rejected))
    return out


# text ---------------------------------------------------------------------------------------------

def _clock(seconds: float) -> str:
    m = int(seconds // 60)
    return f"{m // 60}h{m % 60:02d}m" if m >= 60 else f"{m}m"


def _since(started: str) -> str:
    try:
        t = datetime.fromisoformat(started)
        return _clock((datetime.now(timezone.utc) - t).total_seconds())
    except ValueError:
        return "?"


def format_report(snap: dict, previous: dict | None = None, elapsed: float = 0.0, now: str = "") -> str:
    """The report as text. `previous` (the snapshot `elapsed` seconds ago) gives speed and time left."""
    run = snap["run"]
    if not run:
        return "no runs yet"
    quotas = ", ".join(f"{c} {g}/{w}" for c, (g, w) in snap["quotas"].items())
    fresh = sum(not a["carried"] for a in snap["accepted"])
    carried = sum(a["carried"] and not a.get("manual") for a in snap["accepted"])
    manual = sum(bool(a.get("manual")) for a in snap["accepted"])
    head = (f"{now + ' ' if now else ''}run #{run['id']} {run['status']}, {_since(run['started'])} "
            f"since start | {quotas} | reviewed {snap['reviewed']}: "
            f"{fresh} accepted, {len(snap['rejected'])} rejected"
            + (f" | plus {carried} approved earlier and still waiting" if carried else "")
            + (f" | {manual} on the manual list (no free copy)" if manual else ""))
    lines = [head]
    before = {a["id"]: a["progress"] for a in (previous or {}).get("accepted", []) if a["progress"]}
    if snap["accepted"]:
        lines.append("ACCEPTED")
    for a in snap["accepted"]:
        score = f"score {a['score']:.2f} ({a['model'].replace('claude-', '')})" if a["score"] is not None else "no score"
        p = a["progress"]
        if a["state"] != "approved":
            status = "in your inbox" if a["state"] == "inbox" else a["state"]
        elif a.get("manual"):
            status = "on the manual list: no free copy, fetch it yourself"
        elif p and p["total"] and p["started"]:
            status = (f"downloading {p['done']}/{p['total']} chapters: {p['pct']}% done, "
                      f"{round(100 - p['pct'], 1)}% left")
            old = before.get(a["id"])
            if old and elapsed > 0 and p["done"] > old["done"]:
                speed = (p["done"] - old["done"]) / elapsed
                status += f" | {speed:.1f} ch/s, about {_clock((p['total'] - p['done']) / speed)} to go"
        else:
            status = "waiting to download"
        lines.append(f"  #{a['id']} {a['title']} [{a['site']}] {score} - {status}"
                     + (" (approved earlier)" if a["carried"] else ""))
        if a["reason"] and not status.startswith(("waiting", "on the manual")):
            lines.append(f"      why: {a['reason'][:160]}")
    if snap["rejected"]:
        lines.append("REJECTED")
    for r in snap["rejected"]:
        score = f"score {r['score']:.2f}" if r["score"] is not None else "no score"
        lines.append(f"  #{r['id']} {r['title']} [{r['site']}] {score} - {r.get('stage', '')}: "
                     f"{r['reason'][:160]}")
    return "\n".join(lines)


def watch(state_path, every: float = 180.0, out=None, cfg=None) -> int:
    """Print the report now and then every `every` seconds until the run ends."""
    from . import runner
    out = out or sys.stdout
    previous, last = None, time.monotonic()
    while True:
        with State(state_path) as st:
            if cfg is not None:
                runner.recover_interrupted(st, cfg)
            cfgs = [cfg] if cfg is not None else []
            snap = snapshot(st, language=getattr(cfg, "language", None), cfgs=cfgs)
        now = time.monotonic()
        print(format_report(snap, previous, now - last, datetime.now().strftime("%H:%M")), file=out, flush=True)
        previous, last = snap, now
        if not snap["run"] or snap["run"]["status"] != "running":
            return 0
        time.sleep(every)
