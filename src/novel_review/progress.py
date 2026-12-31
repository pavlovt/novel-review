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
from .filters import Candidate, matching_categories
from .site_health import plain
from .sources_index import host_of
from .state import State

ACCEPTED = ("approved", "downloaded", "inbox")
_HAS_FILE_STATES = ("downloaded", "inbox", "discarded", "read")
SAMPLE_CHAPTERS = 4   # the review's sample (3 first, 1 recent) is cached by lncrawl: not yet a download
_STAGE_LABELS = {
    "stage1": "Metadata filter",
    "stage2_keywords": "Keyword screen",
    "stage2_ai": "AI synopsis screen",
    "stage4": "Text checks",
    "stage5": "AI review",
    "dedup": "Duplicate check",
    "manual": "Manual list",
    "error": "Error",
}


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


def _latest_score(state: State, nid: int) -> dict | None:
    scores = state.get_scores(nid)
    return scores[-1] if scores else None


def _score(state: State, nid: int) -> tuple[float | None, str]:
    last = _latest_score(state, nid)
    return (last["total"], last["model"]) if last else (None, "")


def _stage_label(stage: str) -> str:
    return _STAGE_LABELS.get(stage, stage)


def _download_info(n: dict, manual: bool, err_stage: dict | None, progress: dict | None,
                   live: dict | None) -> tuple[str, str]:
    state = n["state"]
    nid = n["id"]
    if n.get("file_path") or state in _HAS_FILE_STATES:
        if state == "inbox":
            return "downloaded", "Downloaded (in inbox)"
        return "downloaded", f"Downloaded ({state})"
    if manual:
        return "manual", "Manual list (no free copy)"
    if (live and nid in live["active_downloads"]) or (progress and progress.get("started")):
        return "started", "Downloading"
    if live and nid in live["queued_downloads"]:
        return "queued", "Queued (not started)"
    if err_stage and err_stage["data"].get("stage") == "download":
        return "error", "Failed"
    if state == "rejected":
        return "skipped", "Not downloaded"
    return "not_started", "Not started"


def _gave_up(err_stage: dict) -> bool:
    """No run tries the book again by itself (see runner._error_exhausted)."""
    from .runner import MAX_ERROR_ATTEMPTS
    data = err_stage["data"]
    return bool(data.get("permanent") or data.get("attempts", 0) >= MAX_ERROR_ATTEMPTS)


def _status_badge(n: dict, dl_status: str, manual: bool, err_stage: dict | None,
                  pending_batch: bool, is_reviewing: bool, review_stage: str) -> tuple[str, str]:
    if is_reviewing:
        return (f"Reviewing: {review_stage}" if review_stage else "Reviewing"), "running"
    if n["state"] == "rejected":
        return "Rejected", "rejected"
    if n["state"] == "inbox":
        return "Downloaded", "approved"
    if n["state"] in ("downloaded", "discarded", "read"):
        return f"Downloaded ({n['state']})" if n["state"] != "downloaded" else "Downloaded", "approved"
    if manual:
        return "Manual list", "hold"
    if dl_status == "started":
        return "Downloading", "running"
    if dl_status == "queued":
        return "Queued", "hold"
    if pending_batch:
        return "Pending batch", "hold"
    if err_stage:
        return ("Failed, gave up" if _gave_up(err_stage) else "Failed, will be tried again"), "failed"
    if n["state"] == "approved":
        return "Approved", "approved"
    return n["state"].capitalize(), "hold"


def _given_away(b: dict) -> bool:
    """A failed book you replaced: no run takes it up before you allow it."""
    return b["replaced"] and b["status_class"] == "failed"


def _next_try(b: dict, quotas: dict[str, tuple[int, int]], off: set[str], finished: bool) -> str:
    """When a book that failed is tried again."""
    if b["gave_up"]:
        return "failed too often: only when you allow it, below"
    if host_of(b["site"]) in off:
        return f"when {b['site']} is turned on again"
    got, wanted = quotas.get(b["category"], (0, 0))
    if wanted and got >= wanted:
        return f"in the next run: {b['category']} already has its {wanted} books"
    return "in the next run" if finished else "later in this run, or in the next one"


def _list_order(b: dict) -> int:
    """What is being worked on first, what is done last."""
    if b["is_reviewing"]:
        return 0
    if b["state"] == "candidate" and not b["pending_batch"]:
        return 4
    return {"started": 1, "queued": 2, "not_started": 3, "downloaded": 5}.get(b["download_status"], 4)


def _enrich_item(state: State, n: dict, run: dict, live: dict | None,
                 progress: dict | None = None) -> dict:
    nid = n["id"]
    last_score = _latest_score(state, nid)
    score = last_score["total"] if last_score else None
    model = last_score["model"] if last_score else ""
    criteria = last_score["criteria"] if last_score and isinstance(last_score["criteria"], dict) else {}
    stage5 = state.get_stage(nid, "stage5")
    stage2_ai = state.get_stage(nid, "stage2_ai")
    manual_stage = state.get_stage(nid, "manual")
    err_stage = state.get_stage(nid, "error")
    raw_flags = (stage5["data"].get("red_flags") if stage5 else None)
    red_flags = [str(f) for f in raw_flags] if isinstance(raw_flags, list) else []
    manual = n["state"] == "approved" and not n["file_path"] and manual_stage is not None
    pending_batch = bool(state.is_pending(nid))
    is_reviewing = bool(live and live["current_book_id"] == nid)
    review_stage = (live["current_book_stage"] if is_reviewing else "") or ""

    stage = ""
    stage_reason = ""
    if n["state"] == "rejected":
        row = state.db.execute(
            "SELECT stage, reason FROM stage_results WHERE novel_id=? AND verdict='reject' "
            "ORDER BY ts DESC LIMIT 1", (nid,)).fetchone()
        if row:
            stage = row["stage"]
            stage_reason = row["reason"] or ""

    review_text = (
        (last_score["reason"] if last_score and last_score.get("reason") else "")
        or (stage5["reason"] if stage5 and stage5.get("reason") else "")
        or (stage2_ai["reason"] if stage2_ai and stage2_ai.get("reason") else "")
        or stage_reason
        or ""
    )
    dl_status, dl_label = _download_info(n, manual, err_stage, progress, live)
    status_label, status_class = _status_badge(
        n, dl_status, manual, err_stage, pending_batch, is_reviewing, review_stage)

    return {
        "id": nid,
        "title": n["title"],
        "author": n.get("author") or "",
        "site": n["site"],
        "score": score,
        "model": model,
        "criteria": criteria,
        "red_flags": red_flags,
        "review_text": review_text,
        "reason": n["reason"] or "",
        "state": n["state"],
        "confirmed": n["confirmed"],
        "chapters": n["chapters"],
        "cycle": n["cycle"],
        "url": fetch_url(n),
        "progress": progress,
        "carried": n["updated"] < run["started"],
        "manual": manual,
        "error_reason": (err_stage["reason"] or "") if err_stage else "",
        "error_plain": plain(err_stage["reason"] or "unknown error") if err_stage else "",
        "error_attempts": err_stage["data"].get("attempts", 1) if err_stage else 0,
        "error_step": err_stage["data"].get("stage", "") if err_stage else "",
        "error_when": err_stage["ts"] if err_stage else "",
        "gave_up": bool(err_stage and _gave_up(err_stage)),
        "replaced": bool(err_stage and err_stage["data"].get("replaced")),
        "pending_batch": pending_batch,
        "is_reviewing": is_reviewing,
        "review_stage": review_stage,
        "stage": stage,
        "stage_label": _stage_label(stage) if stage else "",
        "stage_reason": stage_reason,
        "download_status": dl_status,
        "download_label": dl_label,
        "status_label": status_label,
        "status_class": status_class,
    }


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
    out = {
        "run": run,
        "quotas": state.quota_status(run_id) if run else {},
        "accepted": [],
        "rejected": [],
        "in_progress": [],
        "active": [],     # both of the above without the failed ones, in the order the page shows
        "failed": [],     # latest first
        "reviewed": 0,
        "live": None,
        "batch": None,
        "elapsed": "",
        "counts": {},
    }
    if not run:
        return out
    live = runner.live_info(run["id"])
    batch = state.get_batch(run.get("batch_id"))
    lang = runner.run_language(state, run_id, cfgs)
    # a finished run lists only what changed while it ran, not later hand actions (undo, dismiss);
    # timestamps are fixed-width UTC ISO strings, so they compare correctly as text
    if run["finished"]:
        novels = state.db.execute(
            "SELECT * FROM novels WHERE run_id = ? OR (run_id IS NULL AND ((state = 'approved' AND "
            "updated <= ?) OR (updated >= ? AND updated <= ? AND state IN ('downloaded','inbox','rejected')))) "
            "ORDER BY updated", (run["id"], run["finished"], run["started"], run["finished"]))
    else:
        novels = state.db.execute(
            "SELECT * FROM novels WHERE run_id = ? OR state = 'approved' OR (updated >= ? AND state IN "
            "('downloaded','inbox','rejected')) ORDER BY updated", (run["id"], run["started"]))
    # Runs of one language can go side by side, and the lists above are picked by time: a book in the
    # folder of another run that went meanwhile is that run's, unless this one took it up.
    # The run that took a book up is stored with it (seen_run); the folder says it for the books
    # that were decided before that was stored.
    others = state.db.execute(
        "SELECT id, batch_id FROM runs WHERE id != ? AND started <= ? AND (finished IS NULL OR finished >= ?)",
        (run["id"], run["finished"] or "9999", run["started"])).fetchall()
    beside_runs = {r["id"] for r in others}
    beside = {r["batch_id"] for r in others if r["batch_id"] not in (None, run["batch_id"])}
    touched = set(live["touched_books"]) if live else set()

    def of_another_run(n: dict) -> bool:
        if run["id"] in (n["seen_run"], n["run_id"]) or n["id"] in touched:
            return False
        return n["seen_run"] in beside_runs or n["batch_id"] in beside

    accepted, rejected = [], []
    seen_ids: set[int] = set()
    for r in novels:
        n = dict(r)
        if library.book_language(state, n, cfgs) != lang or of_another_run(n):   # the one rule: batch first, then the site
            continue
        item = _enrich_item(state, n, run, live)
        seen_ids.add(item["id"])
        if n["state"] == "rejected":
            rejected.append(item)
        else:
            accepted.append(item)
    # books of earlier runs that wait for you on the manual list are not this run's news: /manual has them
    accepted = [a for a in accepted if not (a["manual"] and a["carried"])]
    # nor are failed books you replaced: another book has their place, and the list of all failed books has them
    accepted = [a for a in accepted if not _given_away(a)]
    waiting = [a for a in accepted if a["state"] == "approved" and not a["manual"]]
    found = chapter_progress([a["url"] for a in waiting], lncrawl_db)
    for a in waiting:
        done, total = found.get(a["url"], (0, a["chapters"] or 0))
        a["progress"] = {"done": done, "total": total,
                         "started": a["url"] in found and done > SAMPLE_CHAPTERS,
                         "pct": round(100 * done / total, 1) if total else 0.0}
        if live and a["id"] in live.get("cycle_progress", {}):
            at, of, title = live["cycle_progress"][a["id"]]
            a["progress"] = None   # counted in books, not in chapters
            a["download_status"] = "started"
            a["download_label"] = a["status_label"] = f"Downloading book {at} of {of}"
            a["download_title"] = title
            continue
        if a["progress"]["started"] and a["download_status"] in ("not_started", "queued"):
            a["download_status"] = "started"
            a["download_label"] = "Downloading"
            if not a["is_reviewing"]:
                a["status_label"] = "Downloading"
                a["status_class"] = "running"

    accepted.sort(key=lambda a: a["download_status"] != "started")   # what is downloading comes first

    in_progress: list[dict] = []
    cand_rows: list[dict] = []
    if live:
        for nid in live["touched_books"]:
            if nid in seen_ids:
                continue
            row = state.get_novel(nid)
            if row is not None and row["state"] == "candidate":
                cand_rows.append(row)
                seen_ids.add(nid)
        cur_id = live["current_book_id"]
        if cur_id is not None and cur_id not in seen_ids:
            row = state.get_novel(cur_id)
            if row is not None and row["state"] == "candidate":
                cand_rows.append(row)
                seen_ids.add(cur_id)
    if not run["finished"]:
        extra_rows = state.db.execute(
            "SELECT * FROM novels WHERE state = 'candidate' AND updated >= ? ORDER BY updated",
            (run["started"],)).fetchall()
        for r in extra_rows:
            if r["id"] in seen_ids:
                continue
            n = dict(r)
            if library.book_language(state, n, cfgs) != lang or of_another_run(n):
                continue
            has_activity = (
                state.is_pending(n["id"])
                or state.get_stage(n["id"], "error") is not None
                or state.get_stage(n["id"], "dedup") is not None
                or state.get_stage(n["id"], "stage2_ai") is not None
            )
            if has_activity:
                cand_rows.append(n)
                seen_ids.add(n["id"])
    for n in cand_rows:
        in_progress.append(_enrich_item(state, n, run, live))
    in_progress = [b for b in in_progress if not _given_away(b)]
    in_progress.sort(key=lambda x: (not x["is_reviewing"], not x["pending_batch"], x["id"]))

    fresh_accepted = sum(not a["carried"] for a in accepted)
    carried = sum(a["carried"] for a in accepted)
    downloading = sum(a["download_status"] == "started" for a in accepted)
    downloaded = sum(a["download_status"] == "downloaded" for a in accepted)
    not_started = sum(a["download_status"] in ("not_started", "queued") for a in accepted)
    manual = sum(bool(a["manual"]) for a in accepted)
    pending = sum(bool(x["pending_batch"]) for x in [*in_progress, *accepted])
    errors = sum(bool(x["error_reason"]) for x in [*in_progress, *accepted])

    everything = [*in_progress, *accepted]
    failed = [b for b in everything if b["status_class"] == "failed"]
    off = {host_of(h) for c in (cfgs.values() if isinstance(cfgs, dict) else cfgs) for h in c.off_sites}
    quotas = state.quota_status(run_id)
    configs = list(cfgs.values() if isinstance(cfgs, dict) else cfgs)
    for b in failed:
        row = Candidate.from_row(state.get_novel(b["id"]))
        fits = [c for cfg in configs for c in matching_categories(row, cfg) if c in quotas]
        # a category with room, if it fits one; else one that is full
        b["category"] = next((c for c in fits if quotas[c][0] < quotas[c][1]), fits[0] if fits else "")
        b["next_try"] = _next_try(b, quotas, off, bool(run["finished"]))
    failed.sort(key=lambda b: b["error_when"], reverse=True)

    out.update(
        active=sorted((b for b in everything if b["status_class"] != "failed"), key=_list_order),
        failed=failed,
        accepted=accepted,
        rejected=rejected,
        in_progress=in_progress,
        reviewed=fresh_accepted + len(rejected),
        live=live,
        batch=batch,
        elapsed=_since(run["started"]),
        counts={
            "accepted": fresh_accepted,
            "rejected": len(rejected),
            "carried": carried,
            "downloading": downloading,
            "downloaded": downloaded,
            "not_started": not_started,
            "manual": manual,
            "pending": pending,
            "errors": errors,
        },
    )
    return out


# text ---------------------------------------------------------------------------------------------

def _clock(seconds: float) -> str:
    m = int(seconds // 60)
    return f"{m // 60}h{m % 60:02d}m" if m >= 60 else f"{m}m"


def _since(started: str) -> str:
    return duration(started)


def duration(started: str, finished: str | None = None) -> str:
    """How long a run took, or has been going when it has not finished."""
    try:
        end = datetime.fromisoformat(finished) if finished else datetime.now(timezone.utc)
        return _clock((end - datetime.fromisoformat(started)).total_seconds())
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
        if not snap["run"] or snap["run"]["status"] not in ("running", "paused"):
            return 0
        if cfg is not None and snap["run"]["status"] == "paused" and not runner.run_live(cfg, snap["run"]["id"]):
            return 0   # nothing runs it any more; it waits to be continued
        time.sleep(every)
