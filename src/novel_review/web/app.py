"""FastAPI app: candidates list and novel detail. Plain forms, POST-redirect-GET."""
from __future__ import annotations

import html
import logging
import os
import re
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .. import cycle_store, library, read_downloads
from ..config import load_config
from ..filters import Candidate, matching_categories
from ..site_health import plain
from ..state import State
from .run_screens import _back, configs_by_language, pipeline_stages, posted, safe_next

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
STATES = ["candidate", "rejected", "approved", "downloaded", "inbox", "discarded", "read"]
# action -> (new state, decision recorded)
ACTIONS = {"approve": ("approved", "approve"), "reject": ("rejected", "reject"),
           "confirm": ("rejected", "reject"),   # you agree with the program's rejection
           "re-review": ("candidate", None),
           "read": ("read", "read"),
           "unread": ("candidate", None),   # a book marked read that has no file: back to review
           # download now counts as your approval; the file arrives in the inbox
           "download": ("approved", "approve")}
# action -> (button label, states it is offered in). None of them applies once the book has a
# file: from then on it is handled in the inbox and on the read list.
ALLOWED = {"approve": ("Approve", ("candidate", "rejected")),
           "reject": ("Reject", ("candidate", "approved")),
           "confirm": ("Confirm rejection", ("rejected",)),
           "re-review": ("Re-review", ("rejected", "approved")),
           "read": ("Already read", ("candidate", "approved", "rejected")),
           "unread": ("Not read after all", ("read",)),
           "download": ("Download now", ("candidate", "approved", "rejected"))}
# extra choices of the state filter: who decided. "rejected" itself is every rejected book.
CONFIRMED_FILTERS = {"rejected-unconfirmed": "rejected, not confirmed by you",
                     "rejected-confirmed": "confirmed rejected",
                     "approved-confirmed": "confirmed approved"}
VERDICTS = ["pass", "reject", "hold"]
PAGE_SIZE = 200


def _stage_results(state: State, novel_id: int) -> list[dict]:
    rows = state.db.execute("SELECT stage FROM stage_results WHERE novel_id=? ORDER BY ts, stage",
                            (novel_id,)).fetchall()
    return [state.get_stage(novel_id, r["stage"]) for r in rows]


def _other_stages(state: State, novel_id: int) -> list[dict]:
    """Recorded stage rows outside the fixed pipeline (calibration, errors)."""
    known = {"stage1", "stage2_keywords", "stage2_ai", "stage4", "stage5", "dedup"}
    return [r for r in _stage_results(state, novel_id) if r["stage"] not in known]


def _original_of(state: State, novel: dict) -> dict | None:
    """The book this one was rejected as a duplicate of, its run (`batch`, if any), and
    `why`: the rest of the reason. None when it was not, or when the original is no longer stored."""
    m = re.match(r"duplicate of #(\d+)", novel["reason"] or "") if novel["state"] == "rejected" else None
    other = state.get_novel(int(m[1])) if m else None
    if other is None:
        return None
    return {**other, "batch": state.get_batch(other["batch_id"]), "why": novel["reason"][m.end():]}


def allowed_actions(novel: dict) -> list[tuple[str, str]]:
    """(action, label) pairs that make sense for the novel's state."""
    if novel["file_path"]:
        return []
    return [(act, label) for act, (label, states) in ALLOWED.items() if novel["state"] in states
            and not (act == "confirm" and novel["confirmed"])]


_DOWNLOADING: set[int] = set()
_DOWNLOADING_LOCK = threading.Lock()
_REFUSED: dict[int, str] = {}   # novel id -> why the last 'download now' did not start (a run holds the lock)


def _is_downloading(novel_id: int) -> bool:
    with _DOWNLOADING_LOCK:
        return novel_id in _DOWNLOADING


def default_downloader(db_path, config_path, novel_id: int) -> None:
    """Download one novel to the inbox in a background thread."""
    from .. import engine, runner
    cfg = load_config(config_path or "config.yaml")
    cfgs = list(configs_by_language(config_path).values()) or [cfg]

    with _DOWNLOADING_LOCK:
        if novel_id in _DOWNLOADING:
            return   # already on its way; a second thread would only be refused by the first's lock
        _DOWNLOADING.add(novel_id)
        _REFUSED.pop(novel_id, None)

    def work() -> None:
        try:
            with State(db_path) as st:
                row = st.get_novel(novel_id) or {}
                if row.get("run_id") and row.get("state") == "approved" and not row.get("file_path"):
                    runner.download_for_run(st, cfg, novel_id, cfgs=cfgs)
                else:
                    runner.download_now(st, cfg, novel_id, cfgs=cfgs)
        except (runner.RunLocked, engine.CannotStart) as e:
            # a run holds the lock, or Windows is out of virtual memory: nothing is wrong with the
            # book, so no error stage; the status box says why nothing happened
            log.warning("download of #%s refused: %s", novel_id, e)
            with _DOWNLOADING_LOCK:
                _REFUSED[novel_id] = str(e)
        except Exception as e:
            log.exception("download of #%s failed", novel_id)
            try:
                with State(db_path) as st:
                    st.set_stage(novel_id, "error", "hold", f"#{novel_id} download: {e}")
            except Exception:
                log.exception("could not record download error for #%s", novel_id)
        finally:
            with _DOWNLOADING_LOCK:
                _DOWNLOADING.discard(novel_id)

    threading.Thread(target=work, daemon=True).start()


def is_cross_site(request: Request) -> bool:
    """A browser request that another site's page caused. Requests that carry neither header
    (curl, scripts) cannot be forged by a web page, so they pass."""
    if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
        return True
    origin = request.headers.get("origin")
    return origin is not None and urlsplit(origin).netloc != request.headers.get("host")


def create_app(db_path, config_path=None, run_starter=None, opener=None,
               fetch=None, downloader=None, allowed_hosts=None, chatter=None,
               source_count=None, book_download=None) -> FastAPI:
    """`allowed_hosts` (Host header values, port ignored) turns on a host check that stops DNS
    rebinding; None leaves it off."""
    downloader = downloader or default_downloader
    app = FastAPI(title="novel-review")
    if allowed_hosts:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)

    @app.middleware("http")
    async def refuse_cross_site_changes(request: Request, call_next):
        # Any page open in this browser can post a form to this server; refuse those.
        if request.method not in ("GET", "HEAD", "OPTIONS") and is_cross_site(request):
            return PlainTextResponse("cross-site request refused", status_code=403)
        return await call_next(request)

    app.state.db_path = db_path
    app.state.config_path = config_path
    app.state.read_jobs = read_downloads.ReadDownloads()
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")  # autoescape on for .html

    # base.html asks on every page: parse the config only when the file has changed
    inbox_link: tuple = (None, False)  # ((path, mtime_ns, size), shown)

    def _show_inbox_link() -> bool:
        nonlocal inbox_link
        path = Path(config_path or "config.yaml")
        try:
            info = path.stat()
            key = (path, info.st_mtime_ns, info.st_size)
            cached_key, shown = inbox_link
            if key == cached_key:
                return shown
            try:
                shown = bool(load_config(path).ui.show_inbox)
            except OSError:
                raise  # may pass without the file changing, so do not remember it
            except Exception:  # noqa: BLE001 - a broken config stays broken until it changes
                shown = False
            inbox_link = (key, shown)
            return shown
        except OSError:  # missing/unreadable config defaults to hidden
            return False

    templates.env.globals["show_inbox_link"] = _show_inbox_link

    @app.get("/run-active")
    def run_active():
        """Whether a run, check or download is working (the desktop shell asks before closing)."""
        from .. import runner
        from ..config import language_configs
        if app.state.jobs.running() or app.state.read_jobs.running() \
                or app.state.site_jobs.running():
            return {"active": True}
        try:   # a run of any language counts
            cfgs = language_configs(config_path or "config.yaml").values()
            return {"active": any(runner.closing_interrupts(c) for c in cfgs)}
        except Exception:  # noqa: BLE001 - no usable config means no run can be going
            return {"active": False}

    @app.get("/")
    def home(request: Request):
        """The dashboard. The Candidates page used to live here: a link to a filtered one still works."""
        query = request.url.query
        return RedirectResponse(f"/candidates?{query}" if query else "/dashboard", status_code=303)

    @app.get("/candidates")
    def candidates(request: Request, state: str = "", site: str = "", q: str = "",
                   category: str = "", stage: str = "", verdict: str = "", run: str = "", page: int = 1):
        # the categories of every language's config (their names differ: Russian ones end in -ru);
        # a category is matched with the config it belongs to. No config: no category filter.
        cfgs = configs_by_language(config_path)
        owner = {cat: c for c in cfgs.values() for cat in c.categories}
        cfg = owner.get(category)
        with State(db_path) as st:
            if state in CONFIRMED_FILTERS:
                verdict_wanted, confirmed = state.split("-")
                novels = [n for n in st.all_novels()     # an approved book may be downloaded by now
                          if (n["state"] == "rejected") == (verdict_wanted == "rejected")
                          and bool(n["confirmed"]) == (confirmed == "confirmed")]
            else:
                novels = st.all_novels(state or None)
            sites = sorted({n["site"] for n in st.all_novels()})
            stage_names = [r[0] for r in st.db.execute(
                "SELECT DISTINCT stage FROM stage_results ORDER BY stage")]
            runs = st.batches()
            chosen = next((b for b in runs if str(b["id"]) == run), None)
            if chosen:
                # books from before runs were kept have no run of their own: they are "legacy" too
                old = chosen["folder"] == library.LEGACY_BATCH
                novels = [n for n in novels if n["batch_id"] == chosen["id"] or (
                    old and n["batch_id"] is None
                    and library.book_language(st, n, cfgs.values()) == chosen["language"])]
            elif run:
                novels = []
            if site:
                novels = [n for n in novels if n["site"] == site]
            if q:
                novels = [n for n in novels if q.lower() in n["title"].lower()]
            if category and owner:      # a category no config has matches nothing
                novels = [n for n in novels
                          if cfg and category in matching_categories(Candidate.from_row(n), cfg)]
            by_novel = st.stage_rows_by_novel()
            shown = []
            for n in novels:
                stages = by_novel.get(n["id"], [])
                # the stage filter and the verdict filter look at the last stage the novel reached
                last = stages[-1] if stages else {"stage": "", "verdict": ""}
                if (stage and last["stage"] != stage) or (verdict and last["verdict"] != verdict):
                    continue
                n["stage_reason"] = "; ".join(
                    f"{s['stage']}: {s['verdict']}" + (
                        f" ({plain(s['reason']) if s['stage'] == 'error' else s['reason']})" if s["reason"] else "")
                    for s in stages)
                shown.append(n)
        total = len(shown)                  # matches after every filter, before the page slice
        pages = max(1, -(-total // PAGE_SIZE))
        page = min(max(page, 1), pages)
        shown = shown[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]
        link = lambda n: str(request.url.include_query_params(page=n))
        return templates.TemplateResponse(request, "candidates.html", {
            "page": page, "pages": pages, "total": total,
            "prev_url": link(page - 1) if page > 1 else None,
            "next_url": link(page + 1) if page < pages else None,
            "novels": shown, "states": STATES, "confirmed_filters": CONFIRMED_FILTERS, "sites": sites, "stages": stage_names,
            "categories": list(owner), "verdicts": VERDICTS,
            "runs": runs, "f_run": run, "f_state": state, "f_site": site, "q": q, "f_category": category,
            "f_stage": stage, "f_verdict": verdict})

    @app.get("/novel/{novel_id}")
    def detail(request: Request, novel_id: int):
        with State(db_path) as st:
            novel = st.get_novel(novel_id)
            if novel is None:
                raise HTTPException(404, "no such novel")
            cfgs = list(configs_by_language(config_path).values())
            lang = library.book_language(st, novel, cfgs)
            ctx = {"novel": novel, "actions": allowed_actions(novel),
                   "stages": pipeline_stages(st, novel),
                   "other_stages": _other_stages(st, novel_id),
                   "scores": st.get_scores(novel_id), "decisions": st.decisions(novel_id),
                   "samples": st.samples(novel_id), "batch": None,
                   "favorite": st.get_favorite(novel_id), "category_labels": [],
                   "import_batches": [], "default_batch_id": "",
                   "original": _original_of(st, novel),
                   "parts": st.cycle_parts(novel_id) if novel["cycle"] else [],
                   "in_cycle": None if novel["cycle"] else st.cycle_of([novel["url"]])}
            ctx["missing"] = cycle_store.missing(ctx["parts"])
            if ctx["favorite"]:
                chosen = st.categories_by_novel().get(novel_id, set())
                ctx["category_labels"] = [c["name"] for c in st.categories() if c["id"] in chosen]
            if not novel["file_path"]:
                lang_batches = st.batches(lang)
                import_batches = [{"id": str(b["id"]), "label": b["folder"]} for b in lang_batches]
                hand_entry = next(
                    (b for b in import_batches if b["label"].casefold() == library.HAND_BATCH.casefold()),
                    None,
                )
                if hand_entry is None:
                    hand_entry = {"id": "hand", "label": library.HAND_BATCH}
                    import_batches.append(hand_entry)
                cur_bid = str(novel["batch_id"]) if novel.get("batch_id") is not None else ""
                if any(b["id"] == cur_bid for b in import_batches):
                    default_batch_id = cur_bid
                else:
                    default_batch_id = hand_entry["id"]
                ctx["import_batches"] = import_batches
                ctx["default_batch_id"] = default_batch_id
            ctx["batch"] = st.get_batch(novel.get("batch_id"))
        downloading = _is_downloading(novel_id)
        ctx["downloading"] = downloading
        ctx["job"] = app.state.read_jobs.job if app.state.read_jobs.waiting(novel_id) else None
        ctx["job_url"] = "/read/job"
        cycle_job = app.state.jobs.job
        if novel["cycle"] and cycle_job and cycle_job.kind == "cycle":
            ctx["job"], ctx["job_url"] = cycle_job, "/favorites/job"
        ctx["can_download_read"] = read_downloads.can_download(novel) and not ctx["job"]
        ctx["msg"] = "" if downloading else request.query_params.get("msg", "")
        ctx["err"] = request.query_params.get("err", "")
        return templates.TemplateResponse(request, "detail.html", ctx)

    @app.get("/novel/{novel_id}/download-status", response_class=HTMLResponse)
    def download_status(novel_id: int):
        """HTMX partial polled while a background download is running."""
        if _is_downloading(novel_id):
            with State(db_path) as st:
                run_id = (st.get_novel(novel_id) or {}).get("run_id")
            what = (f"Downloading as part of run #{run_id}&hellip; A run that is going takes it into its "
                    f"queue (a paused one when you resume it)." if run_id
                    else "Downloading&hellip; checking sources.")
            return HTMLResponse(
                f'<p class="msg" hx-get="/novel/{novel_id}/download-status" '
                f'hx-trigger="every 2s" hx-swap="outerHTML">{what}</p>'
            )
        with State(db_path) as st:
            novel = st.get_novel(novel_id)
            if novel is None:
                raise HTTPException(404, "no such novel")
            err_stage = st.get_stage(novel_id, "error")
            manual_stage = st.get_stage(novel_id, "manual")
        refresh = f' <a href="/novel/{novel_id}">Refresh page</a>'
        with _DOWNLOADING_LOCK:
            refused = _REFUSED.get(novel_id)
        if refused and not novel["file_path"]:
            return HTMLResponse(f'<p class="err">Download did not start: {html.escape(refused)}'
                                f'{refresh}</p>')
        if novel["file_path"]:
            name = html.escape(os.path.basename(novel["file_path"]))
            return HTMLResponse(f'<p class="msg">Download succeeded: {name} (moved to inbox).{refresh}</p>')
        if err_stage and err_stage.get("reason"):
            reason = html.escape(err_stage["reason"])
            return HTMLResponse(f'<p class="err">Download failed: {reason}{refresh}</p>')
        if manual_stage and manual_stage.get("reason"):
            reason = html.escape(manual_stage["reason"])
            return HTMLResponse(f'<p class="err">Download did not find a free copy: {reason}{refresh}</p>')
        return HTMLResponse(f'<p class="msg">Download finished.{refresh}</p>')

    @app.post("/novel/{novel_id}/action")
    def action(novel_id: int, body: bytes = Depends(posted)):
        form = parse_qs((body).decode("utf-8", "replace"))
        act = (form.get("action") or [""])[0]
        if act not in ACTIONS:
            raise HTTPException(400, "unknown action")
        new_state, decision = ACTIONS[act]
        with State(db_path) as st:
            novel = st.get_novel(novel_id)
            if novel is None:
                raise HTTPException(404, "no such novel")
            if act not in dict(allowed_actions(novel)):
                raise HTTPException(400, f"'{act}' is not possible for a novel that is "
                                         f"{novel['state']}" + (" and has a file" if novel["file_path"] else ""))
            if act == "unread" and st.get_favorite(novel_id):
                raise HTTPException(400, "this book is in Favorites: remove it from there first")
            scores = st.get_scores(novel_id)
            run_id = None   # the run that rejected a book you now want: it goes back into that run
            if act in ("approve", "download"):
                from .. import runner
                run_id = runner.rejecting_run(st, novel, list(configs_by_language(config_path).values()))
            if act in ("re-review", "unread"):
                # a fresh review: old stage rows (an earlier synopsis pass, a manual or error
                # note) and a waiting batch entry would short-cut or mislabel it
                st.clear_stages(novel_id)
                st.drop_pending(novel_id)
            elif act == "read":
                st.drop_pending(novel_id)
            elif decision == "approve":
                st.clear_stages(novel_id, ["manual", "error"])   # else the fetch skips the book
            if act == "confirm":
                st.confirm_rejection(novel_id)
            else:
                st.set_state(novel_id, new_state, reason=f"{act} by user", by_user=True)
            if run_id:
                st.put_in_run(novel_id, run_id)
            if decision:
                st.add_decision(novel_id, decision, ai_total=scores[-1]["total"] if scores else None)
        back = safe_next((form.get("next") or [""])[0], default=f"/novel/{novel_id}")
        if act == "download" or run_id:
            try:
                downloader(db_path, config_path, novel_id)
            except Exception as e:  # noqa: BLE001 - shown to the user
                with State(db_path) as st:
                    st.set_stage(novel_id, "error", "hold", f"#{novel_id} download: {e}")
                return _back(back, err=f"Download failed to start: {e}")
            where = f" in run #{run_id}" if run_id else ""
            return _back(back, msg=f"Download started{where} — checking sources...")
        if (act == "read" and read_downloads.can_download({**novel, "state": "read"})   # kept too
                and (err := app.state.download_read([novel_id]))):
            return _back(back, err=f"Marked as read, but not downloaded: {err}")
        return RedirectResponse(back, status_code=303)

    from .run_screens import register
    register(app, templates, db_path, config_path, run_starter, opener)
    from .favorite_screens import register as register_favorites
    register_favorites(app, templates, db_path, config_path, source_count, book_download)
    from .read_screens import register as register_read
    register_read(app, templates, db_path, config_path, book_download)
    from .config_screens import register6
    register6(app, templates, config_path, db_path, fetch)
    from .site_screens import register_sites
    register_sites(app, templates, db_path, config_path)
    from .insight_screens import register7
    register7(app, templates, db_path, config_path)
    from .rejection_screens import register as register_rejections
    register_rejections(app, templates, db_path, config_path, chatter)
    return app
