"""Screens for runs: dashboard, new run, review inbox, shelves, possible duplicates.
Plain forms, POST-redirect-GET; messages travel in the ?msg= / ?err= query (escaped on output)."""
from __future__ import annotations

import asyncio
import email.parser
import email.policy
import logging
import math
import os
import tempfile
import threading
from collections import Counter
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, StreamingResponse

from .. import library, progress, runner
from ..config import language_configs, load_config
from ..library import LibraryError
from ..runner import run_language as runner_language
from ..state import ACTIVE_RUN_STATUSES, State

log = logging.getLogger(__name__)
_NEWER_REJECTABLE = {"candidate", "approved", "downloaded"}
MIN_POLL_SECONDS = 1.0
MAX_POLL_SECONDS = 60.0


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
    if not path or not str(path).strip():
        raise LibraryError("EPUB path is empty")
    p = Path(path)
    if p.is_symlink():
        raise LibraryError(f"refusing symlink path: {p}")
    if p.suffix.lower() != ".epub":
        raise LibraryError(f"not an .epub file: {p}")
    resolved = p.resolve()
    if resolved.suffix.lower() != ".epub":
        raise LibraryError(f"not an .epub file: {resolved}")
    if not resolved.is_file():
        raise LibraryError(f"EPUB file not found: {p}")
    if not hasattr(os, "startfile"):
        raise LibraryError("opening files is only supported on Windows")
    os.startfile(str(resolved))  # type: ignore[attr-defined]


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
    sep = "&" if "?" in path else "?"
    return RedirectResponse(path + (f"{sep}{q}" if q else ""), status_code=303)


def safe_next(raw: str, default: str = "/inbox") -> str:
    """Allow only known local return targets (prevents open redirects and query injection)."""
    if raw in ("/inbox", "/shelves", "/read", "/batches"):
        return raw
    if raw.startswith("/novel/") and raw[len("/novel/"):].isascii() and raw[len("/novel/"):].isdigit():
        return raw
    parts = urlsplit(raw)
    if not parts.scheme and not parts.netloc and parts.path == "/batches" and not parts.fragment:
        qs = parse_qs(parts.query)
        params: dict[str, str] = {}
        lang = (qs.get("lang") or [""])[0]
        if lang in ("en", "ru"):
            params["lang"] = lang
        open_id = (qs.get("open") or [""])[0]
        if open_id.isascii() and open_id.isdigit():
            params["open"] = open_id
        return "/batches" + (f"?{urlencode(params)}" if params else "")
    return default


def _back_run(lang: str, err: str) -> RedirectResponse:
    params = {"err": err}
    if lang == "ru":
        params = {"lang": "ru", "err": err}
    return RedirectResponse("/run?" + urlencode(params), status_code=303)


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
            active_ids = [r[0] for r in st.db.execute(
                "SELECT id FROM runs WHERE status IN ('running', 'paused') ORDER BY id DESC")]
            active_rows = [{**st.get_run(i), "quotas": st.quota_status(i)} for i in active_ids]
            counts = Counter(n["state"] for n in st.all_novels())
            try:
                cfgs = list(language_configs(config_path or "config.yaml").values())
            except Exception:  # noqa: BLE001 - the quota names still tell the language
                cfgs = []
            active_runs = []
            for r in active_rows:
                lang = runner_language(st, r["id"], cfgs)
                ctrl = runner.live_info(r["id"])
                active_runs.append({
                    "language": lang,
                    "label": {"en": "English", "ru": "Russian"}[lang],
                    "run": r,
                    "live": progress.snapshot(st, r["id"], cfgs=cfgs),
                    "control": ctrl,
                    "controllable": ctrl is not None,
                    "batch": st.get_batch(r.get("batch_id")),
                })
            # one block per language that has had a run: an English and a Russian run can go together
            groups = []
            for r in runs:
                lang = runner_language(st, r["id"], cfgs)
                if any(g["language"] == lang for g in groups):
                    continue
                groups.append({
                    "language": lang,
                    "label": {"en": "English", "ru": "Russian"}[lang],
                    "latest": r,
                    "live": progress.snapshot(st, r["id"], cfgs=cfgs),
                })
            latest = runs[0] if runs else None
            first = groups[0] if groups else {}
        return {
            "latest": latest,
            "runs": runs,
            "counts": sorted(counts.items()),
            "inbox": counts.get("inbox", 0),
            "live": first.get("live"),
            "groups": groups,
            "active_runs": active_runs,
        }

    @app.get("/dashboard")
    def dashboard(request: Request):
        return page(request, "dashboard.html", dashboard_ctx())

    @app.get("/dashboard/events")
    async def dashboard_events(poll_seconds: float = 2.0):
        """Server-sent events: the live part of the dashboard, re-sent whenever it changes while
        a run is active (running or paused). With no active run the stream ends after one event
        and the browser reconnects after `retry` ms, so a run started later is picked up too."""
        if not math.isfinite(poll_seconds):
            poll_seconds = 2.0
        poll_seconds = max(MIN_POLL_SECONDS, min(poll_seconds, MAX_POLL_SECONDS))

        async def stream():
            last = None
            yield "retry: 5000\n\n"
            while True:
                ctx = await asyncio.to_thread(dashboard_ctx)
                html = templates.get_template("_dashboard_live.html").render(ctx)
                if html != last:
                    last = html
                    yield "event: dashboard\n" + "".join(
                        f"data: {line}\n" for line in html.splitlines()) + "\n"
                if not ctx["active_runs"]:
                    return
                await asyncio.sleep(poll_seconds)
        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache"})

    # new run -----------------------------------------------------------------
    @app.get("/run")
    def run_form(request: Request):
        initial_lang = request.query_params.get("lang", "en")
        if initial_lang not in ("en", "ru"):
            initial_lang = "en"
        en_error = ""
        try:
            en_cfg = cfg()
        except LibraryError as e:
            en_cfg, en_error = None, str(e)
        ru, ru_error = ru_cfg()
        run_config = {
            "en": {
                "code": "en",
                "label": "English",
                "categories": [{"name": k, "default": en_cfg.default_quota.get(k, 5)}
                               for k in en_cfg.categories] if en_cfg else [],
                "sites": sorted(en_cfg.sites) if en_cfg else [],
                "error": en_error,
            },
            "ru": {
                "code": "ru",
                "label": "Russian",
                "categories": [{"name": k, "default": ru.default_quota.get(k, 3)}
                               for k in ru.categories] if ru else [],
                "sites": sorted(ru.sites) if ru else [],
                "error": ru_error,
            },
        }
        return page(request, "run.html", {
            "languages": [run_config["en"], run_config["ru"]],
            "initial_lang": initial_lang,
            "active_lang": run_config[initial_lang],
            "run_config": run_config,
        })

    def _start_run(form: dict[str, list[str]], forced_lang: str | None = None) -> RedirectResponse:
        lang = forced_lang or _one(form, "lang") or "en"
        if lang not in ("en", "ru"):
            return _back("/run", err=f"unknown language: {lang}")
        if lang == "ru":
            c, error = ru_cfg()
            if c is None:
                return _back_run(lang, error)
            target_cfg = ru_path
            lang_label = "Russian"
            empty_err = "tick at least one Russian category"
            msg_prefix = "Russian run started: "
        else:
            try:
                c = cfg()
            except LibraryError as e:
                return _back_run(lang, str(e))
            target_cfg = config_path
            lang_label = "English"
            empty_err = "tick at least one category"
            msg_prefix = "run started: "
        quotas = {}
        for cat in dict.fromkeys(form.get("cat", [])):
            if cat not in c.categories:
                return _back_run(lang, f"category '{cat}' does not belong to {lang_label}")
            n = _int(_one(form, f"n_{cat}"))
            if not n:
                return _back_run(lang, f"enter a whole number above 0 for {cat}")
            quotas[cat] = n
        if not quotas:
            return _back_run(lang, empty_err)
        sites = list(dict.fromkeys(form.get("site", [])))
        if c.sites:
            for site in sites:
                if site not in c.sites:
                    return _back_run(lang, f"site '{site}' does not belong to {lang_label}")
        try:
            run_starter(db_path, target_cfg, quotas, sites, *_batch_args(form))
        except Exception as e:  # noqa: BLE001 - shown to the user
            return _back_run(lang, f"could not start the run: {e}")
        return _back("/dashboard", msg=msg_prefix + ", ".join(f"{cat} {n}" for cat, n in quotas.items()))

    @app.post("/run/ru")
    async def run_start_ru(request: Request):
        """A run for Russian books: reviewed on author.today, downloaded from a free site."""
        return _start_run(_form(await request.body()), forced_lang="ru")

    @app.post("/run")
    async def run_start(request: Request):
        return _start_run(_form(await request.body()))

    @app.post("/run/{run_id}/pause")
    def pause_run_route(run_id: int):
        with State(db_path) as st:
            r = st.get_run(run_id)
            if r is None:
                return _back("/dashboard", err=f"run #{run_id} not found")
            if r["finished"] is not None or r["status"] not in ACTIVE_RUN_STATUSES:
                return _back("/dashboard", err=f"run #{run_id} is not active")
            if not runner.pause_run(run_id, st):
                return _back("/dashboard", err=f"run #{run_id} cannot be paused (not controlled by this server)")
        return _back("/dashboard", msg=f"pause requested for run #{run_id}")

    @app.post("/run/{run_id}/resume")
    def resume_run_route(run_id: int):
        with State(db_path) as st:
            r = st.get_run(run_id)
            if r is None:
                return _back("/dashboard", err=f"run #{run_id} not found")
            if r["finished"] is not None or r["status"] != "paused":
                return _back("/dashboard", err=f"run #{run_id} is not paused")
            if not runner.resume_run(run_id, st):
                return _back("/dashboard", err=f"run #{run_id} cannot be resumed (not controlled by this server)")
        return _back("/dashboard", msg=f"resumed run #{run_id}")

    @app.post("/run/{run_id}/stop")
    def stop_run_route(run_id: int):
        with State(db_path) as st:
            r = st.get_run(run_id)
            if r is None:
                return _back("/dashboard", err=f"run #{run_id} not found")
            if r["finished"] is not None or r["status"] not in ACTIVE_RUN_STATUSES:
                return _back("/dashboard", err=f"run #{run_id} is not active")
            if not runner.stop_run(run_id, st):
                return _back("/dashboard", err=f"run #{run_id} cannot be stopped (not controlled by this server)")
        return _back("/dashboard", msg=f"stop requested for run #{run_id}")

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

    def _multipart_fields(content_type: str, body: bytes) -> tuple[tuple[str, bytes] | None, dict[str, str]]:
        """Extract the (filename, bytes) of the 'file' part and text form fields from multipart/form-data."""
        if not content_type.lower().startswith("multipart/form-data"):
            return None, {}
        header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1", "replace")
        msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(header + body)
        uploaded: tuple[str, bytes] | None = None
        fields: dict[str, str] = {}
        for part in msg.iter_parts():
            if part.get_content_disposition() != "form-data":
                continue
            name = part.get_param("name", header="content-disposition")
            if name == "file":
                uploaded = ((part.get_filename() or "").strip(), part.get_payload(decode=True) or b"")
            elif isinstance(name, str) and name:
                payload = part.get_payload(decode=True) or b""
                fields[name] = payload.decode("utf-8", "replace").strip()
        return uploaded, fields

    @app.post("/novel/{novel_id}/import")
    async def import_book_file(request: Request, novel_id: int):
        """Attach a manually downloaded .epub, .fb2, or .fb2.zip file to this book and move it to the inbox."""
        from .. import fb2
        back = f"/novel/{novel_id}"
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > fb2.MAX_BOOK_BYTES + 1024 * 1024:
            return _back(back, err="file is too large")
        body = await request.body()
        if len(body) > fb2.MAX_BOOK_BYTES + 1024 * 1024:
            return _back(back, err="file is too large")
        uploaded, fields = _multipart_fields(request.headers.get("content-type", ""), body)
        if uploaded is None:
            return _back(back, err="choose a file to import")
        filename, data = uploaded
        if not data:
            return _back(back, err="uploaded file is empty")
        if len(data) > fb2.MAX_BOOK_BYTES:
            return _back(back, err="file is too large")
        raw_batch = fields.get("batch_id", "")
        try:
            c = cfg()
            cfgs = list(configs_by_language(config_path).values()) or [c]
            with State(db_path) as st:
                novel = st.get_novel(novel_id)
                if novel is None:
                    return _back("/inbox", err="no such novel")
                if novel["file_path"]:
                    return _back(back, err="this book already has a file")
                lang = library.book_language(st, novel, cfgs)
                bid: int | None = None
                if raw_batch and raw_batch != "hand":
                    bid = _int(raw_batch)
                    chosen = st.get_batch(bid) if bid is not None else None
                    if chosen is None or chosen["language"] != lang:
                        return _back(back, err="choose a valid batch for this book's language")
                with tempfile.TemporaryDirectory(prefix="novel-import-") as tmp:
                    tmp_epub = Path(tmp) / "book.epub"
                    if fb2.is_valid_epub(data):
                        tmp_epub.write_bytes(data)
                    elif Path(filename).suffix.lower() in (".fb2", ".zip"):
                        fb2.fb2_to_epub(data, tmp_epub, fallback_title=novel["title"],
                                        fallback_author=novel["author"] or "")
                    else:
                        return _back(back, err="choose a valid .epub, .fb2, or .fb2.zip file")
                    if raw_batch == "hand":
                        target_batch_id = library.named_batch(st, lang, library.HAND_BATCH)["id"]
                    else:
                        target_batch_id = bid
                    target = library.add_to_inbox(st, c, novel_id, tmp_epub, cfgs=cfgs,
                                                  batch_id=target_batch_id)
                    st.clear_stages(novel_id, ["manual", "error"])
                    st.drop_pending(novel_id)
        except (LibraryError, fb2.Fb2Error, OSError) as e:
            return _back(back, err=f"could not import file: {e}")
        return _back(back, msg=f"imported to inbox ({target.parent.name})")

    # inbox -------------------------------------------------------------------
    def _inbox_ctx(st: State) -> dict:
        cfgs = list(configs_by_language(config_path).values())
        on_shelves = st.novel_shelves_by_novel()

        def card(n):
            scores = st.get_scores(n["id"])
            ns = on_shelves.get(n["id"], [])
            return {**n, "score": scores[-1] if scores else None,
                    "stages": pipeline_stages(st, n),
                    "file_name": os.path.basename(n["file_path"] or ""),
                    # its card offers only the shelves of its own language
                    "language": library.book_language(st, n, cfgs),
                    "on_shelves": ns,
                    "on_shelf_ids": {s["shelf_id"] for s in ns},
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
            cfgs = list(configs_by_language(config_path).values()) or [c]
            shelf_id = _int(_one(form, "shelf"))
            if act == "accept" and shelf_id is None:
                return _back("/inbox", err="choose a shelf (create one under Shelves first)")
            with State(db_path) as st:
                for nid in ids:
                    try:
                        if act == "accept":
                            library.accept(st, c, nid, shelf_id, cfgs=cfgs)
                        elif act == "discard":
                            library.discard(st, c, nid, cfgs=cfgs)
                        elif act == "undo":
                            library.undo_discard(st, c, nid, cfgs=cfgs)
                        elif act == "read":
                            library.mark_read(st, c, nid, cfgs=cfgs)
                        elif act == "unread":
                            library.undo_read(st, c, nid, cfgs=cfgs)
                        else:
                            novel = st.get_novel(nid)
                            if novel is None or not novel["file_path"]:
                                raise LibraryError("book has no file")
                            try:
                                library.check_library_epub(c, novel["file_path"], must_exist=True, cfgs=cfgs)
                            except LibraryError:
                                # an imported book may still sit where it was found, outside the
                                # library: then its recorded file: URL must name exactly this file
                                if not (novel.get("site") == "local"
                                        and str(novel.get("url") or "").startswith("file:")):
                                    raise
                                p = Path(novel["file_path"])
                                if p.is_symlink():
                                    raise LibraryError(f"refusing symlink path: {p}") from None
                                resolved = p.resolve()
                                if resolved.suffix.lower() != ".epub":
                                    raise LibraryError(f"not an .epub file: {resolved}") from None
                                if not resolved.is_file():
                                    raise LibraryError(f"EPUB file not found: {p}") from None
                                if resolved.as_uri() != novel["url"]:
                                    raise LibraryError(
                                        f"local EPUB path does not match recorded URL: {p}") from None
                            opener(novel["file_path"])
                        done += 1
                    except (LibraryError, OSError) as e:
                        errors.append(str(e))
        except LibraryError as e:
            errors.append(str(e))
        back = safe_next(_one(form, "next"), default="/inbox")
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
            c = cfg()
            cfgs = list(configs_by_language(config_path).values()) or [c]
            with State(db_path) as st:
                n = library.delete_discarded(st, c, cfgs=cfgs)
        except (LibraryError, OSError) as e:
            return _back("/inbox", err=str(e))
        return _back("/inbox", msg=f"deleted {n} discarded files")

    # shelves -----------------------------------------------------------------
    @app.get("/shelves")
    def shelves(request: Request):
        with State(db_path) as st:
            books = st.shelf_books()
            lang, books = only_lang(request, st, books)
            shelf_list = st.shelves(lang or None)     # a language's shelves hold its books only
            seen: dict[int, dict] = {}
            for b in books:
                seen.setdefault(b["id"], b)
            chosen, bar, _ = only_batch(request, st, list(seen.values()), lang)
            if chosen:
                books = [b for b in books if b.get("batch_id") == chosen]
            for s in shelf_list:
                s["books"] = [b for b in books if b["on_shelf_id"] == s["id"]]
            names = batch_names(st)
            on_shelves = st.novel_shelves_by_novel()
            book_shelf_ids = {nid: {e["shelf_id"] for e in entries}
                              for nid, entries in on_shelves.items()}
        return page(request, "shelves.html", {"shelves": shelf_list, "lang": lang, "batches": bar,
                                              "batch": chosen, "batch_names": names,
                                              "book_shelf_ids": book_shelf_ids})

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
            from_sid = _int(_one(form, "from_shelf"))
            if nid is None or sid is None:
                raise LibraryError("choose a book and a shelf")
            cfgs = list(configs_by_language(config_path).values()) or [c]
            library.move_book(st, c, nid, sid, from_shelf_id=from_sid, cfgs=cfgs)
            return "book moved"
        return await shelf_op(request, fn)

    @app.post("/shelves/remove")
    async def shelf_remove(request: Request):
        def fn(st, c, form):
            nid, sid = _int(_one(form, "id")), _int(_one(form, "shelf"))
            if nid is None or sid is None:
                raise LibraryError("choose a book and a shelf")
            cfgs = list(configs_by_language(config_path).values()) or [c]
            library.remove_from_shelf(st, c, nid, sid, cfgs=cfgs)
            return "removed from shelf"
        return await shelf_op(request, fn)

    # batches -----------------------------------------------------------------
    def _batches_url(lang: str = "", open_id: int = 0) -> str:
        params: dict[str, str] = {}
        if lang in ("en", "ru"):
            params["lang"] = lang
        if open_id:
            params["open"] = str(open_id)
        return "/batches" + (f"?{urlencode(params)}" if params else "")

    @app.get("/batches")
    def batches_page(request: Request):
        from .app import allowed_actions

        raw_lang = request.query_params.get("lang", "")
        lang = raw_lang if raw_lang in ("en", "ru") else ""
        open_batch = _int(request.query_params.get("open", "")) or 0

        with State(db_path) as st:
            all_batches = st.batches()
            shown_batches = [b for b in all_batches if not lang or b["language"] == lang]
            shown_ids = {b["id"] for b in shown_batches}
            all_shelves = st.shelves()
            shelves_by_lang = {
                "en": [s for s in all_shelves if s["language"] == "en"],
                "ru": [s for s in all_shelves if s["language"] == "ru"],
            }
            batches_by_lang = {
                "en": [b for b in all_batches if b["language"] == "en"],
                "ru": [b for b in all_batches if b["language"] == "ru"],
            }
            on_shelves_map = st.novel_shelves_by_novel()
            stages_by_novel = st.stage_rows_by_novel()
            latest_scores: dict[int, dict] = {}
            for r in st.db.execute("SELECT novel_id, model, total, reason FROM scores ORDER BY id"):
                latest_scores[r["novel_id"]] = dict(r)
            latest_rejections: dict[int, dict] = {}
            for r in st.db.execute("SELECT id, novel_id FROM rejections ORDER BY id"):
                latest_rejections[r["novel_id"]] = {"id": r["id"]}

            grouped: dict[int, dict[str, list[dict]]] = {
                bid: {"inbox": [], "discarded": [], "other": []} for bid in shown_ids
            }
            if shown_ids:
                placeholders = ",".join("?" * len(shown_ids))
                rows = st.db.execute(
                    f"SELECT * FROM novels WHERE batch_id IN ({placeholders}) ORDER BY id",
                    tuple(shown_ids),
                )
                import json
                for row in rows:
                    n = dict(row)
                    for col in ("alt_names", "genres", "tags"):
                        n[col] = json.loads(n[col])
                    n["has_mtl"] = bool(n["has_mtl"])
                    if n["state"] == "read":
                        continue
                    novel_stages = stages_by_novel.get(n["id"], [])
                    if (n["state"] == "approved" and not n["file_path"]
                            and any(s["stage"] == "manual" for s in novel_stages)):
                        continue
                    bucket = grouped[n["batch_id"]]
                    score = latest_scores.get(n["id"])
                    if n["state"] in ("inbox", "shelved"):
                        ns = on_shelves_map.get(n["id"], [])
                        bucket["inbox"].append({
                            **n,
                            "score": score,
                            "stages": pipeline_stages(st, n),
                            "file_name": os.path.basename(n["file_path"] or ""),
                            "on_shelves": ns,
                            "on_shelf_ids": {s["shelf_id"] for s in ns},
                        })
                    elif n["state"] == "discarded":
                        bucket["discarded"].append({
                            **n,
                            "score": score,
                            "stages": pipeline_stages(st, n),
                            "file_name": os.path.basename(n["file_path"] or ""),
                            "rejection": latest_rejections.get(n["id"]),
                        })
                    else:
                        stage_reason = "; ".join(
                            f"{s['stage']}: {s['verdict']}" + (f" ({s['reason']})" if s["reason"] else "")
                            for s in novel_stages
                        )
                        bucket["other"].append({
                            **n,
                            "score": score,
                            "stage_reason": stage_reason,
                            "actions": allowed_actions(n),
                        })

            batch_views = []
            for b in shown_batches:
                g = grouped[b["id"]]
                total = len(g["inbox"]) + len(g["discarded"]) + len(g["other"])
                batch_views.append({
                    **b,
                    "inbox_books": g["inbox"],
                    "has_selectable_inbox": any(n["state"] == "inbox" for n in g["inbox"]),
                    "discarded_books": g["discarded"],
                    "other_books": g["other"],
                    "total": total,
                    "shelves": shelves_by_lang.get(b["language"], []),
                    "move_targets": [t for t in batches_by_lang.get(b["language"], []) if t["id"] != b["id"]],
                    "back_url": _batches_url(lang, b["id"]),
                })

        return page(request, "batches.html", {
            "batches": batch_views,
            "lang": lang,
            "open_batch": open_batch,
        })

    @app.post("/batches/create")
    async def batch_create(request: Request):
        form = _form(await request.body())
        filter_lang = _one(form, "filter_lang")
        if filter_lang not in ("en", "ru"):
            filter_lang = ""
        target_lang = _one(form, "lang")
        if target_lang not in ("en", "ru"):
            target_lang = "en"
        try:
            with State(db_path) as st:
                bid = library.create_batch(st, cfg(), _one(form, "name"), target_lang)
        except (LibraryError, OSError) as e:
            return _back(_batches_url(filter_lang), err=str(e))
        open_id = bid if (not filter_lang or filter_lang == target_lang) else 0
        return _back(_batches_url(filter_lang, open_id), msg="batch created")

    @app.post("/batches/{batch_id}/rename")
    async def batch_rename(request: Request, batch_id: int):
        form = _form(await request.body())
        back = safe_next(_one(form, "next"), default="/batches")
        try:
            with State(db_path) as st:
                library.rename_batch(st, cfg(), batch_id, _one(form, "name"))
        except (LibraryError, OSError) as e:
            return _back(back, err=str(e))
        return _back(back, msg="batch renamed")

    @app.post("/batches/{batch_id}/delete")
    async def batch_delete(request: Request, batch_id: int):
        form = _form(await request.body())
        back = safe_next(_one(form, "next"), default="/batches")
        try:
            with State(db_path) as st:
                library.delete_batch(st, cfg(), batch_id)
        except (LibraryError, OSError) as e:
            return _back(back, err=str(e))
        parts = urlsplit(back)
        qs = parse_qs(parts.query)
        lang = (qs.get("lang") or [""])[0]
        open_id = _int((qs.get("open") or [""])[0]) or 0
        clean_back = _batches_url(lang, 0 if open_id == batch_id else open_id)
        return _back(clean_back, msg="batch deleted")

    @app.post("/batches/move")
    async def batch_move_books(request: Request):
        form = _form(await request.body())
        back = safe_next(_one(form, "next"), default="/batches")
        ids = [i for i in (_int(x) for x in form.get("id", [])) if i is not None]
        target_batch_id = _int(_one(form, "target_batch"))
        if not ids or target_batch_id is None:
            return _back(back, err="choose a book and a target batch")
        done, errors = 0, []
        try:
            c = cfg()
            cfgs = list(configs_by_language(config_path).values()) or [c]
            with State(db_path) as st:
                for nid in ids:
                    try:
                        library.move_book_to_batch(st, c, nid, target_batch_id, cfgs=cfgs)
                        done += 1
                    except (LibraryError, OSError) as e:
                        errors.append(str(e))
        except LibraryError as e:
            errors.append(str(e))
        return _back(back, msg=f"moved to batch: {done} done" if done else "", err="; ".join(errors))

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
                        c = cfg()
                        cfgs = list(configs_by_language(config_path).values()) or [c]
                        library.discard(st, c, newer, cfgs=cfgs)
                    elif novel["state"] in _NEWER_REJECTABLE:
                        st.set_state(newer, "rejected", reason=f"duplicate of #{older}")
        except (LibraryError, OSError) as e:
            return _back("/duplicates", err=str(e))
        return _back("/duplicates", msg=f"recorded: {answer}")
