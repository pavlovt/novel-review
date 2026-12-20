"""Screens for runs: dashboard, new run, review inbox, shelves, possible duplicates.
Plain forms, POST-redirect-GET; messages travel in the ?msg= / ?err= query (escaped on output)."""
from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections import Counter
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, StreamingResponse

from .. import library, progress
from ..config import language_configs, load_config
from ..library import LibraryError
from ..runner import run_language as runner_language
from ..state import State

log = logging.getLogger(__name__)
_NEWER_REJECTABLE = {"candidate", "approved", "downloaded"}


# The fixed pipeline, in order (PLAN §3): (stage key in stage_results, label).
PIPELINE = [("stage1", "Metadata filter"), ("stage2_keywords", "Keyword screen"),
            ("stage2_ai", "AI synopsis screen"), ("stage4", "Text checks"),
            ("stage5", "AI review"), ("dedup", "Duplicate check")]
_HAS_FILE = {"downloaded", "inbox", "shelved", "discarded", "read"}


def _fmt(v) -> str:
    if isinstance(v, dict):
        return ", ".join(f"{k}: {_fmt(x)}" for k, x in v.items())
    if isinstance(v, (list, tuple)):
        return ", ".join(_fmt(x) for x in v) or "none"
    return f"{v:.2f}" if isinstance(v, float) else str(v)


def pipeline_stages(st: State, novel: dict) -> list[dict]:
    """One row per pipeline stage for the inbox badges and the detail page. verdict is
    pass / reject / hold, or "none" when the stage has not run. Stages that only record failures
    (keyword screen, duplicate check) count as passed when a later stage ran or the file exists."""
    rows = {key: st.get_stage(novel["id"], key) for key, _ in PIPELINE + [("error", ""), ("manual", "")]}
    out = []
    for i, (key, label) in enumerate(PIPELINE):
        r = rows[key]
        if r:
            verdict, reason, data = r["verdict"], r["reason"] or "", r["data"]
        else:
            later = any(rows[k] for k, _ in PIPELINE[i + 1:] if k != "dedup")
            implied = (key == "stage2_keywords" and later) or (
                key == "dedup" and novel["state"] in _HAS_FILE and novel.get("file_path"))
            verdict, reason, data = ("pass", "nothing flagged", {}) if implied else ("none", "", {})
        flags = data.get("red_flags")   # the stage 5 review's red flags; older rows have none
        out.append({"key": key, "label": label, "verdict": verdict, "reason": reason,
                    "data": [(k, _fmt(v)) for k, v in data.items()],
                    "flags": [str(f) for f in flags] if isinstance(flags, list) else [],
                    "ts": r["ts"] if r else ""})
    has_file = bool(novel.get("file_path"))
    out.append({"key": "download", "label": "Full download",
                "verdict": "pass" if has_file else ("hold" if rows["error"] or rows["manual"] else "none"),
                "reason": os.path.basename(novel["file_path"]) if has_file
                else (rows["error"]["reason"] if rows["error"]
                      else rows["manual"]["reason"] if rows["manual"] else ""),
                "data": [], "flags": [], "ts": ""})
    return out


def open_file(path: str) -> None:
    """Open an EPUB in the default app (Windows only)."""
    if not hasattr(os, "startfile"):
        raise LibraryError("opening files is only supported on Windows")
    os.startfile(path)  # type: ignore[attr-defined]


def configs_by_language(config_path) -> dict:
    """{language: config} for config.yaml and the config.<language>.yaml files next to it; {} when
    none can be read (the screens then go by site names and offer no categories)."""
    try:
        return language_configs(config_path or "config.yaml")
    except Exception:  # noqa: BLE001 - a screen must still open without a usable config
        return {}


def default_run_starter(db_path, config_path, quotas: dict[str, int], sites: list[str],
                        batch_name: str = "", batch_id: int | None = None) -> None:
    """Start a run in a background thread (a batch of its own, named `batch_name` if you gave a
    name, or the old `batch_id` for a top-up). runner/anthropic are imported lazily."""
    import anthropic

    from .. import runner
    from ..ai_review import Reviewer
    from ..openrouter import client_for
    cfg = load_config(config_path or "config.yaml")
    with State(db_path) as st:
        rules = st.active_rules()
    reviewer = Reviewer(anthropic.Anthropic(), cfg, rules, free_client=client_for(cfg))

    def work() -> None:
        try:
            with State(db_path) as st:
                runner.run(st, cfg, quotas, reviewer, sites=sites or None,
                           batch_name=batch_name, batch_id=batch_id)
        except Exception:
            log.exception("background run failed")

    threading.Thread(target=work, daemon=True).start()


def default_missing(state: State, run_id: int) -> dict[str, int] | None:
    try:
        from .. import runner
        return runner.missing(state, run_id)
    except Exception:  # noqa: BLE001 - runner may be unavailable
        return None


def _form(body: bytes) -> dict[str, list[str]]:
    return parse_qs(body.decode("utf-8", "replace"))


def _one(form: dict, key: str) -> str:
    return (form.get(key) or [""])[0].strip()


def _batch_args(form: dict) -> tuple:
    """The optional batch name of a new-run form, as extra arguments for the run starter."""
    name = _one(form, "batch_name")
    return (name,) if name else ()


def _int(text: str) -> int | None:
    return int(text) if text.isdigit() else None


def _back(path: str, msg: str = "", err: str = "") -> RedirectResponse:
    q = urlencode({k: v for k, v in (("msg", msg), ("err", err)) if v})
    return RedirectResponse(path + (f"?{q}" if q else ""), status_code=303)


def register(app: FastAPI, templates, db_path, config_path, run_starter=None, missing=None,
             opener=None) -> None:
    run_starter = run_starter or default_run_starter
    missing = missing or default_missing
    opener = opener or open_file

    def cfg():
        try:
            return load_config(config_path or "config.yaml")
        except Exception as e:
            raise LibraryError(f"cannot load config: {e}") from e

    # The Russian run has its own config (config.ru.yaml next to config.yaml): its own categories,
    # sources and prompts. The English run never reads it.
    ru_path = Path(config_path or "config.yaml").with_name("config.ru.yaml")

    def ru_cfg():
        """(config, error text): the Russian config, or why there is none."""
        if not ru_path.is_file():
            return None, f"{ru_path.name} not found next to the config; Russian runs need it"
        try:
            return load_config(ru_path), ""
        except Exception as e:  # noqa: BLE001 - shown to the user
            return None, f"cannot load {ru_path.name}: {e}"

    def config_for(quotas: dict) -> Path | None:
        """The config file whose categories these quotas are for: the Russian one when every
        category is its own, else the normal one (None = the default config)."""
        ru, _ = ru_cfg()
        return ru_path if ru and quotas and all(c in ru.categories for c in quotas) else config_path

    def page(request: Request, name: str, ctx: dict):
        q = request.query_params
        return templates.TemplateResponse(request, name, {
            "lang": "", "batches": [], "batch": 0, "batch_names": {}, **ctx, "msg": q.get("msg", ""), "err": q.get("err", "")})

    def only_lang(request: Request, st: State, novels: list[dict]) -> tuple[str, list[dict]]:
        """(language, novels of that language) for ?lang=en|ru; anything else keeps them all. The
        language of a book is library.book_language: its batch's, else its site's."""
        lang = request.query_params.get("lang", "")
        if lang not in ("en", "ru"):
            return "", novels
        cfgs = list(configs_by_language(config_path).values())
        return lang, [n for n in novels if library.book_language(st, n, cfgs) == lang]

    def only_batch(request: Request, st: State, novels: list[dict], lang: str, also=()):
        """(batch id or 0, the batches that have books in `novels` or `also`, novels of the chosen
        batch) for ?batch=ID. Books are kept per batch, so this is how you read one batch at a time.
        `also` holds the other books the page lists (the inbox's discarded ones), so that a batch
        whose books were all discarded can still be chosen."""
        counts = Counter(n.get("batch_id") for n in [*novels, *also])
        # Only the chosen language's batches. Under "All" the languages' batches can share a name
        # (each has its own "legacy"), so the language goes in front to tell them apart.
        bar = [{"id": b["id"], "name": b["folder"] if lang else f"{b['language']}: {b['folder']}",
                "n": counts[b["id"]], "language": b["language"]}
               for b in st.batches(lang or None) if counts.get(b["id"])
               and (not lang or b["language"] == lang)]
        chosen = _int(request.query_params.get("batch", "")) or 0
        if chosen and chosen not in {b["id"] for b in bar}:
            chosen = 0
        return chosen, bar, ([n for n in novels if n.get("batch_id") == chosen] if chosen else novels)

    def batch_names(st: State) -> dict:
        return {b["id"]: b["folder"] for b in st.batches()}

    # dashboard ---------------------------------------------------------------
    def dashboard_ctx() -> dict:
        with State(db_path) as st:
            ids = [r[0] for r in st.db.execute("SELECT id FROM runs ORDER BY id DESC LIMIT 10")]
            runs = [{**st.get_run(i), "quotas": st.quota_status(i)} for i in ids]
            counts = Counter(n["state"] for n in st.all_novels())
            try:
                cfgs = list(language_configs(config_path or "config.yaml").values())
            except Exception:  # noqa: BLE001 - the quota names still tell the language
                cfgs = []
            # one block per language that has had a run: an English and a Russian run can go together
            groups = []
            for r in runs:
                lang = runner_language(st, r["id"], cfgs)
                if any(g["language"] == lang for g in groups):
                    continue
                groups.append({"language": lang, "label": {"en": "English", "ru": "Russian"}[lang],
                               "latest": r, "short": missing(st, r["id"]),
                               "live": progress.snapshot(st, r["id"], cfgs=cfgs)})
            latest = runs[0] if runs else None
            first = groups[0] if groups else {}
        return {"latest": latest, "runs": runs, "counts": sorted(counts.items()),
                "inbox": counts.get("inbox", 0), "short": first.get("short"), "live": first.get("live"),
                "groups": groups}

    @app.get("/dashboard")
    def dashboard(request: Request):
        return page(request, "dashboard.html", dashboard_ctx())

    @app.get("/dashboard/events")
    async def dashboard_events(poll_seconds: float = 2.0):
        """Server-sent events: the live part of the dashboard, re-sent whenever it changes while
        a run is going. With no run going the stream ends after one event and the browser
        reconnects after `retry` ms, so a run started later is picked up too."""
        async def stream():
            last = None
            yield "retry: 5000\n\n"
            while True:
                ctx = dashboard_ctx()
                html = templates.get_template("_dashboard_live.html").render(ctx)
                if html != last:
                    last = html
                    yield "event: dashboard\n" + "".join(
                        f"data: {line}\n" for line in html.splitlines()) + "\n"
                if not any(g["latest"]["status"] == "running" for g in ctx["groups"]):
                    return
                await asyncio.sleep(poll_seconds)
        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache"})

    # new run -----------------------------------------------------------------
    @app.get("/run")
    def run_form(request: Request):
        ru, ru_error = ru_cfg()
        ru_ctx = {"ru_categories": {k: ru.default_quota.get(k, 3) for k in ru.categories} if ru else {},
                  "ru_error": ru_error}
        try:
            c = cfg()
        except LibraryError as e:
            return page(request, "run.html", {"categories": {}, "sites": [], "load_error": str(e), **ru_ctx})
        return page(request, "run.html", {
            "categories": {k: c.default_quota.get(k, 5) for k in c.categories},
            "sites": sorted(c.sites), "load_error": "", **ru_ctx})

    @app.post("/run/ru")
    async def run_start_ru(request: Request):
        """A run for Russian books: reviewed on author.today, downloaded from a free site."""
        form = _form(await request.body())
        ru, error = ru_cfg()
        if ru is None:
            return _back("/run", err=error)
        quotas = {}
        for cat in form.get("cat", []):
            n = _int(_one(form, f"n_{cat}"))
            if cat not in ru.categories or not n:
                return _back("/run", err=f"enter a whole number above 0 for {cat}")
            quotas[cat] = n
        if not quotas:
            return _back("/run", err="tick at least one Russian category")
        try:
            run_starter(db_path, ru_path, quotas, [], *_batch_args(form))
        except Exception as e:  # noqa: BLE001 - shown to the user
            return _back("/run", err=f"could not start the run: {e}")
        return _back("/dashboard", msg="Russian run started: " + ", ".join(f"{c} {n}" for c, n in quotas.items()))

    @app.post("/run")
    async def run_start(request: Request):
        form = _form(await request.body())
        quotas = {}
        for cat in form.get("cat", []):
            n = _int(_one(form, f"n_{cat}"))
            if not n:
                return _back("/run", err=f"enter a whole number above 0 for {cat}")
            quotas[cat] = n
        if not quotas:
            return _back("/run", err="tick at least one category")
        try:
            run_starter(db_path, config_path, quotas, form.get("site", []), *_batch_args(form))
        except Exception as e:  # noqa: BLE001 - shown to the user
            return _back("/run", err=f"could not start the run: {e}")
        return _back("/dashboard", msg="run started: " + ", ".join(f"{c} {n}" for c, n in quotas.items()))

    @app.post("/run/topup")
    async def topup(request: Request):
        run_id = _int(_one(_form(await request.body()), "run_id"))
        with State(db_path) as st:
            short = missing(st, run_id) if run_id else None
            run = st.get_run(run_id) if run_id else None
        if not short:
            return _back("/dashboard", err="nothing to top up")
        try:
            # the top-up goes on with the batch of the run it finishes
            run_starter(db_path, config_for(short), short, [],
                        *(("", run["batch_id"]) if run and run.get("batch_id") else ()))
        except Exception as e:  # noqa: BLE001 - shown to the user
            return _back("/dashboard", err=f"could not start the run: {e}")
        return _back("/dashboard", msg="top-up run started")

    # manual list: accepted books that have no free file ------------------------------------
    @app.get("/manual")
    def manual(request: Request):
        from .. import runner
        from ..dedup import fetch_url
        with State(db_path) as st:
            books = [{**n, "reason": (st.get_stage(n["id"], "manual") or {}).get("reason", ""),
                      "score": (st.get_scores(n["id"]) or [None])[-1]}
                     for n in runner.manual_books(st)]
        for b in books:       # stored urls have no scheme: put https:// back, never link other schemes
            u = fetch_url(b)
            b["link"] = u if urlsplit(u).scheme in ("http", "https") else ""
        return page(request, "manual.html", {"books": books})

    @app.post("/manual/dismiss")
    async def manual_dismiss(request: Request):
        ids = [i for i in (_int(x) for x in _form(await request.body()).get("id", [])) if i is not None]
        if not ids:
            return _back("/manual", err="tick at least one book")
        done = 0
        with State(db_path) as st:
            for nid in ids:
                n = st.get_novel(nid)
                if n and n["state"] == "approved" and not n["file_path"] and st.get_stage(nid, "manual"):
                    st.set_state(nid, "rejected", "manual list: dismissed by user")
                    done += 1
        return _back("/manual", msg=f"dismissed: {done}")

    # inbox -------------------------------------------------------------------
    def _inbox_ctx(st: State) -> dict:
        cfgs = list(configs_by_language(config_path).values())

        def card(n):
            scores = st.get_scores(n["id"])
            return {**n, "score": scores[-1] if scores else None,
                    "stages": pipeline_stages(st, n),
                    "file_name": os.path.basename(n["file_path"] or ""),
                    # its card offers only the shelves of its own language
                    "language": library.book_language(st, n, cfgs),
                    "rejection": st.rejection_of(n["id"]) if n["state"] == "discarded" else None}
        return {"inbox": [card(n) for n in st.all_novels("inbox")],
                "discarded": [card(n) for n in st.all_novels("discarded")],
                "shelves": st.shelves()}

    @app.get("/inbox")
    def inbox(request: Request):
        with State(db_path) as st:
            ctx = _inbox_ctx(st)
            lang, ctx["inbox"] = only_lang(request, st, ctx["inbox"])
            ctx["discarded"] = only_lang(request, st, ctx["discarded"])[1]
            if lang:     # the bar for the ticked books offers the chosen language's shelves
                ctx["shelves"] = [s for s in ctx["shelves"] if s["language"] == lang]
            chosen, bar, ctx["inbox"] = only_batch(request, st, ctx["inbox"], lang, also=ctx["discarded"])
            if chosen:
                ctx["discarded"] = [n for n in ctx["discarded"] if n.get("batch_id") == chosen]
            names = batch_names(st)
            langs = {b["id"]: b["language"] for b in st.batches()}
        return page(request, "inbox.html", {**ctx, "lang": lang, "batches": bar, "batch": chosen,
                                            "batch_names": names, "batch_langs": langs})

    @app.post("/inbox/action")
    async def inbox_action(request: Request):
        form = _form(await request.body())
        act = _one(form, "action")
        ids = [i for i in (_int(x) for x in form.get("id", [])) if i is not None]
        if act not in ("accept", "discard", "open", "undo", "read", "unread") or not ids:
            return _back("/inbox", err="choose an action and at least one book")
        done, errors = 0, []
        try:
            c = cfg()
            shelf_id = _int(_one(form, "shelf"))
            if act == "accept" and shelf_id is None:
                return _back("/inbox", err="choose a shelf (create one under Shelves first)")
            with State(db_path) as st:
                for nid in ids:
                    try:
                        if act == "accept":
                            library.accept(st, c, nid, shelf_id)
                        elif act == "discard":
                            library.discard(st, c, nid)
                        elif act == "undo":
                            library.undo_discard(st, c, nid)
                        elif act == "read":
                            library.mark_read(st, c, nid)
                        elif act == "unread":
                            library.undo_read(st, c, nid)
                        else:
                            novel = st.get_novel(nid)
                            if novel is None or not novel["file_path"]:
                                raise LibraryError("book has no file")
                            opener(novel["file_path"])
                        done += 1
                    except (LibraryError, OSError) as e:
                        errors.append(str(e))
        except LibraryError as e:
            errors.append(str(e))
        back = _one(form, "next")
        if not (back in ("/inbox", "/shelves", "/read")
                or (back.startswith("/novel/") and back[len("/novel/"):].isascii() and back[len("/novel/"):].isdigit())):
            back = "/inbox"
        label = {"read": "marked as read", "unread": "taken off the read list"}.get(act, act)
        return _back(back, msg=f"{label}: {done} done" if done else "", err="; ".join(errors))

    @app.get("/read")
    def read_list(request: Request):
        with State(db_path) as st:
            books = [{**n, "score": (st.get_scores(n["id"]) or [None])[-1],
                      "file_name": os.path.basename(n["file_path"] or "")}
                     for n in st.all_novels("read")]
            lang, books = only_lang(request, st, books)
            chosen, bar, books = only_batch(request, st, books, lang)
            names = batch_names(st)
        return page(request, "read.html", {"books": books, "lang": lang, "batches": bar,
                                           "batch": chosen, "batch_names": names})

    @app.get("/inbox/delete-discarded")
    def delete_confirm(request: Request):
        with State(db_path) as st:
            files = [n for n in st.all_novels("discarded") if n["file_path"]]
        return page(request, "delete_discarded.html", {"files": files})

    @app.post("/inbox/delete-discarded")
    async def delete_discarded(request: Request):
        if _one(_form(await request.body()), "confirm") != "yes":
            return _back("/inbox", err="deletion not confirmed")
        try:
            with State(db_path) as st:
                n = library.delete_discarded(st, cfg())
        except (LibraryError, OSError) as e:
            return _back("/inbox", err=str(e))
        return _back("/inbox", msg=f"deleted {n} discarded files")

    # shelves -----------------------------------------------------------------
    @app.get("/shelves")
    def shelves(request: Request):
        with State(db_path) as st:
            books = st.all_novels("shelved")
            lang, books = only_lang(request, st, books)
            shelf_list = st.shelves(lang or None)     # a language's shelves hold its books only
            chosen, bar, books = only_batch(request, st, books, lang)
            for s in shelf_list:
                s["books"] = [b for b in books if b["shelf_id"] == s["id"]]
            names = batch_names(st)
        return page(request, "shelves.html", {"shelves": shelf_list, "lang": lang, "batches": bar,
                                              "batch": chosen, "batch_names": names})

    async def shelf_op(request: Request, fn) -> RedirectResponse:
        form = _form(await request.body())
        try:
            with State(db_path) as st:
                msg = fn(st, cfg(), form)
        except (LibraryError, OSError) as e:
            return _back("/shelves", err=str(e))
        return _back("/shelves", msg=msg)

    @app.post("/shelves/create")
    async def shelf_create(request: Request):
        def fn(st, c, form):
            lang = _one(form, "lang")
            library.create_shelf(st, c, _one(form, "name"), lang if lang in ("en", "ru") else None)
            return "shelf created"
        return await shelf_op(request, fn)

    @app.post("/shelves/{shelf_id}/rename")
    async def shelf_rename(request: Request, shelf_id: int):
        def fn(st, c, form):
            library.rename_shelf(st, c, shelf_id, _one(form, "name"))
            return "shelf renamed"
        return await shelf_op(request, fn)

    @app.post("/shelves/{shelf_id}/delete")
    async def shelf_delete(request: Request, shelf_id: int):
        def fn(st, c, form):
            library.delete_shelf(st, c, shelf_id)
            return "shelf deleted"
        return await shelf_op(request, fn)

    @app.post("/shelves/move")
    async def shelf_move(request: Request):
        def fn(st, c, form):
            nid, sid = _int(_one(form, "id")), _int(_one(form, "shelf"))
            if nid is None or sid is None:
                raise LibraryError("choose a book and a shelf")
            library.move_book(st, c, nid, sid)
            return "book moved"
        return await shelf_op(request, fn)

    # possible duplicates -------------------------------------------------------
    @app.get("/duplicates")
    def duplicates(request: Request):
        with State(db_path) as st:
            pairs = []
            for link in st.links("possible"):
                a, b = st.get_novel(link["novel_a"]), st.get_novel(link["novel_b"])
                if a and b:
                    pairs.append({"a": a, "b": b, "score": link["score"]})
        return page(request, "duplicates.html", {"pairs": pairs})

    @app.post("/duplicates/resolve")
    async def duplicates_resolve(request: Request):
        form = _form(await request.body())
        a, b, answer = _int(_one(form, "a")), _int(_one(form, "b")), _one(form, "answer")
        if a is None or b is None or answer not in ("same", "different"):
            return _back("/duplicates", err="invalid answer")
        try:
            with State(db_path) as st:
                if st.get_novel(a) is None or st.get_novel(b) is None:
                    raise LibraryError("no such novel")
                st.link_duplicates(a, b, answer)
                if answer == "same":
                    newer, older = max(a, b), min(a, b)
                    novel = st.get_novel(newer)
                    if novel["state"] == "inbox":
                        library.discard(st, cfg(), newer)
                    elif novel["state"] in _NEWER_REJECTABLE:
                        st.set_state(newer, "rejected", reason=f"duplicate of #{older}")
        except (LibraryError, OSError) as e:
            return _back("/duplicates", err=str(e))
        return _back("/duplicates", msg=f"recorded: {answer}")
