"""Screens for runs: dashboard, new run, review inbox, possible duplicates.
Plain forms, POST-redirect-GET; messages travel in the ?msg= / ?err= query (escaped on output)."""
from __future__ import annotations

import asyncio
import email.parser
import email.policy
import logging
import math
import os
import re
import sqlite3
import tempfile
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import Depends, FastAPI, Request
from fastapi.responses import RedirectResponse, StreamingResponse
from markupsafe import Markup

from .. import cycle_store, library, progress, read_downloads, runner
from ..config import language_configs, load_config
from ..filters import Candidate, matching_categories
from ..library import LibraryError
from ..runner import run_language as runner_language
from ..site_health import plain
from ..sources_index import host_of
from ..state import ACTIVE_RUN_STATUSES, State

log = logging.getLogger(__name__)
_NEWER_REJECTABLE = {"candidate", "approved", "downloaded"}
_LOG_START = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d")
FAILED_SHOWN = 30   # failed books named on the dashboard
MIN_POLL_SECONDS = 1.0
MAX_POLL_SECONDS = 60.0
MOST_BOOKS = 9999   # per category, when you change a run
CYCLE_UPLOAD = 5    # the files uploaded together for a cycle may be this many times the largest book


async def posted(request: Request) -> bytes:
    """What a form sent. It is read here, on the server's loop, so that the handler that asks for it can be
    a plain function: the server runs those in a worker thread, and a slow file move or a site that
    does not answer no longer holds up the live dashboard and every other page."""
    return await request.body()


async def uploaded(request: Request) -> bytes | None:
    """`posted` for file uploads: None, unread, when the browser announces more than any import takes."""
    from ..fb2 import MAX_BOOK_BYTES
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_BOOK_BYTES * CYCLE_UPLOAD + 1024 * 1024:
        return None
    return await request.body()


class Watch:
    """Whether anything the dashboard shows may have changed, found out cheaply: the page is built
    again only then, not every two seconds for every open tab. SQLite counts the changes other
    connections make to a database (PRAGMA data_version), so one connection kept open tells; the
    live state of the runs going here has a counter of its own. The times on the page move by the
    minute, and the config decides what is shown."""

    def __init__(self, db_path, config_path) -> None:
        self.paths = {"app": Path(db_path)}
        self.config = Path(config_path or "config.yaml")
        self.dbs: dict[str, sqlite3.Connection] = {}

    def _version(self, name: str) -> int | None:
        if name == "lncrawl" and name not in self.paths:   # it may come to be while a run goes
            found = progress.lncrawl_db_path()
            if found is None:
                return None
            self.paths[name] = found
        try:
            if name not in self.dbs:
                self.dbs[name] = sqlite3.connect(f"file:{self.paths[name].as_posix()}?mode=ro", uri=True,
                                                 timeout=3, check_same_thread=False)
            return self.dbs[name].execute("PRAGMA data_version").fetchone()[0]
        except sqlite3.Error:   # busy or gone: say "changed", so that the page is built as before
            self.close(name)
            return time.monotonic_ns()

    def signature(self) -> tuple:
        try:
            config = self.config.stat().st_mtime_ns
        except OSError:
            config = None
        return (self._version("app"), self._version("lncrawl"), tuple(sorted(runner.live_versions().items())),
                config, int(time.time() // 60))

    def close(self, name: str | None = None) -> None:
        for key in [name] if name else list(self.dbs):
            db = self.dbs.pop(key, None)
            if db is not None:
                db.close()


# The fixed pipeline, in order (PLAN §3): (stage key in stage_results, label).
PIPELINE = [("stage1", "Metadata filter"), ("stage2_keywords", "Keyword screen"),
            ("stage2_ai", "AI synopsis screen"), ("stage4", "Text checks"),
            ("stage5", "AI review"), ("dedup", "Duplicate check")]
_HAS_FILE = {"downloaded", "inbox", "discarded", "read"}


def short_run(name: str, limit: int = 48) -> str:
    """A run's name cut to fit a dropdown. A number at its end, as in "... (2)", is kept: it may be
    all that tells two runs of a day apart."""
    if len(name) <= limit:
        return name
    number = re.search(r" \(\d+\)$", name)
    end = "\u2026" + (number.group() if number else "")
    return name[:limit - len(end)].rstrip(" ,") + end


def cycle_tag(novel: dict) -> Markup:
    """The mark beside the title of a row that is a whole cycle."""
    n = novel.get("cycle") or 0
    return Markup(f' <span class="state state-cycle">cycle, {int(n)} books</span>') if n else Markup("")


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
    """Open an EPUB in the default app, or the folder of a cycle in the file manager (Windows only)."""
    if not path or not str(path).strip():
        raise LibraryError("EPUB path is empty")
    p = Path(path)
    if p.is_symlink():
        raise LibraryError(f"refusing symlink path: {p}")
    resolved = p.resolve()
    if resolved.is_dir():
        if not hasattr(os, "startfile"):
            raise LibraryError("opening folders is only supported on Windows")
        os.startfile(str(resolved))  # type: ignore[attr-defined]
        return
    if p.suffix.lower() != ".epub":
        raise LibraryError(f"not an .epub file: {p}")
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


START_WAIT = 30.0       # seconds to wait for a run to begin before answering anyway


def default_run_starter(db_path, config_path, quotas: dict[str, int], sites: list[str],
                        batch_name: str = "", batch_id: int | None = None,
                        resume_id: int | None = None, retry: list[int] | None = None, shared=()) -> None:
    """Start a run in a background thread (a batch of its own, named `batch_name` if you gave a
    name, or the existing batch `batch_id`; or the earlier run `resume_id`, continued). The runner and the AI are imported lazily.
    Returns once the run has begun, beside any others that are going; raises when it could not begin."""
    from .. import runner
    from ..ai_review import Reviewer, make_client
    from ..openrouter import client_for
    cfg = load_config(config_path or "config.yaml")
    with State(db_path) as st:
        rules = st.active_rules()
    reviewer = Reviewer(make_client(), cfg, rules, free_client=client_for(cfg))

    begun, ended, failed = threading.Event(), threading.Event(), []

    def on_start(_run_id: int) -> None:
        begun.set()
        ended.set()

    def work() -> None:
        try:
            with State(db_path) as st:
                runner.run(st, cfg, quotas, reviewer, sites=sites or None, batch_name=batch_name,
                           batch_id=batch_id, resume_id=resume_id, retry=retry, shared=shared, on_start=on_start)
        except Exception as e:
            failed.append(e)
            log.exception("background run failed")
        finally:
            ended.set()

    threading.Thread(target=work, daemon=True).start()
    ended.wait(START_WAIT)   # so that the page you come back to shows the run, or why there is none
    if failed and not begun.is_set():
        raise failed[0]


def _form(body: bytes) -> dict[str, list[str]]:
    return parse_qs(body.decode("utf-8", "replace"))


def _one(form: dict, key: str) -> str:
    return (form.get(key) or [""])[0].strip()


def _batch_args(form: dict) -> tuple:
    """The optional batch name of a new-run form, as extra arguments for the run starter."""
    name = _one(form, "batch_name")
    return (name,) if name else ()


def _int(text: str) -> int | None:
    return int(text) if text.isascii() and text.isdigit() else None


def _back(path: str, msg: str = "", err: str = "") -> RedirectResponse:
    q = urlencode({k: v for k, v in (("msg", msg), ("err", err)) if v})
    sep = "&" if "?" in path else "?"
    return RedirectResponse(path + (f"{sep}{q}" if q else ""), status_code=303)


def safe_next(raw: str, default: str = "/inbox") -> str:
    """Allow only known local return targets (prevents open redirects and query injection)."""
    if raw in ("/inbox", "/favorites", "/read", "/batches"):
        return raw
    if raw.startswith("/novel/") and raw[len("/novel/"):].isascii() and raw[len("/novel/"):].isdigit():
        return raw
    parts = urlsplit(raw)
    if not parts.scheme and not parts.netloc and parts.path == "/favorites" and not parts.fragment:
        qs = parse_qs(parts.query)
        kept = {}
        if (qs.get("lang") or [""])[0] in ("en", "ru"):
            kept["lang"] = qs["lang"][0]
        category = (qs.get("category") or [""])[0]
        if category == "none" or (category.isascii() and category.isdigit()):
            kept["category"] = category
        return "/favorites" + (f"?{urlencode(kept)}" if kept else "")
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


def register(app: FastAPI, templates, db_path, config_path, run_starter=None,
             opener=None) -> None:
    run_starter = run_starter or default_run_starter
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

    def localtime(value: str, fmt: str = "%Y-%m-%d %H:%M") -> str:
        """A stored UTC time in this computer's time."""
        try:
            return datetime.fromisoformat(value).astimezone().strftime(fmt)
        except (TypeError, ValueError):
            return value or ""

    templates.env.filters["localtime"] = localtime
    templates.env.filters["short_run"] = short_run
    templates.env.globals["cycle_tag"] = cycle_tag

    # dashboard ---------------------------------------------------------------
    def _when_tried(st: State, book: dict, cfgs: dict) -> tuple[str, str]:
        """(waiting, blocked or gave_up, what it waits for) of a failed book: a run takes it up only
        when its language, site and category are the run's."""
        if runner._error_exhausted(st, book["id"]):
            replaced = st.get_stage(book["id"], "error")["data"].get("replaced")
            return "gave_up", ("you replaced it" if replaced else "failed too often") + ": only when you allow it, below"
        if st.get_stage(book["id"], "manual"):
            return "blocked", "on the Manual list: you fetch it yourself"
        lang = library.book_language(st, book, list(cfgs.values()))
        cfg = cfgs.get(lang)
        if cfg is None:
            return "waiting", "by a later run"
        host = host_of(book["url"])
        if host in {host_of(h) for h in cfg.off_sites}:
            return "blocked", f"not while {host} is switched off in Config"
        cats = matching_categories(Candidate.from_row(book), cfg)
        if not cats:
            return "blocked", "it fits none of the categories in Config"
        run = {"en": "an English", "ru": "a Russian"}[lang]
        return "waiting", f"by {run} run that includes {' or '.join(cats)}"

    def _failed_books(st: State, cfgs: dict) -> dict | None:
        """The books whose last review or download failed, over all runs: when each is tried again,
        and the reasons counted."""
        ids = [nid for (nid,) in st.db.execute(
            "SELECT n.id FROM novels n JOIN stage_results s ON s.novel_id = n.id AND s.stage = 'error' "
            "WHERE n.state IN ('candidate', 'approved') ORDER BY n.id")]
        if not ids:
            return None
        books = []
        for nid in ids:
            book = st.get_novel(nid)
            kind, when = _when_tried(st, book, cfgs)
            books.append({"id": nid, "title": book["title"], "kind": kind, "when": when})
        books.sort(key=lambda b: ("blocked", "gave_up", "waiting").index(b["kind"]))
        kinds = Counter(b["kind"] for b in books)
        return {"total": len(ids), **{k: kinds[k] for k in ("waiting", "blocked", "gave_up")},
                "books": books[:FAILED_SHOWN], "more": max(0, len(books) - FAILED_SHOWN),
                "reasons": Counter(plain(st.get_stage(nid, "error")["reason"] or "unknown error")
                                   for nid in ids).most_common(5)}

    @app.post("/errors/clear")
    def clear_errors():
        with State(db_path) as st:
            ids = [nid for (nid,) in st.db.execute(
                "SELECT n.id FROM novels n JOIN stage_results s ON s.novel_id = n.id AND s.stage = 'error' "
                "WHERE n.state IN ('candidate', 'approved')").fetchall()]
            for nid in ids:
                st.clear_stages(nid, ["error"])
        return _back("/dashboard", msg=f"cleared the failures of {len(ids)} books: a run that covers them tries them again")

    @app.get("/log")
    def log_page(request: Request):
        """The end of novel_review.log, newest first; `problems=1` leaves only warnings and errors."""
        path = Path(db_path).resolve().with_name("novel_review.log")
        problems = request.query_params.get("problems") == "1"
        try:
            with path.open("rb") as f:
                f.seek(max(0, path.stat().st_size - 400_000))
                text = f.read().decode("utf-8", "replace")
        except OSError:
            text = ""
        entries: list[str] = []
        for line in text.splitlines():
            if _LOG_START.match(line) or not entries:
                entries.append(line)
            else:   # a traceback or a summary belongs to the entry above it
                entries[-1] += "\n" + line
        if problems:
            entries = [e for e in entries if re.match(r"\S+ \S+ (WARNING|ERROR|CRITICAL) ", e)]
        return page(request, "log.html", {"entries": entries[:-501:-1], "path": path, "problems": problems})

    def run_config(st, run_id: int):
        """(config, its path) of the language of a run; (None, path) when it cannot be loaded."""
        main = Path(config_path or "config.yaml")
        found = language_configs(main)
        lang = runner_language(st, run_id, list(found.values()))
        return found.get(lang), ru_path if lang == "ru" and ru_path.is_file() else main

    def can_continue(st, r: dict) -> bool:
        """Whether a run has books left to find and nothing is working on it."""
        if r["status"] == "running" or not runner.missing(st, r["id"]):
            return False
        c, _ = run_config(st, r["id"])
        return c is not None and runner.get_control(r["id"]) is None and not runner.run_live(c, r["id"])

    def is_idle(st, r: dict) -> bool:
        """Paused, and nothing works on it: the app was closed."""
        if r["status"] != "paused" or runner.get_control(r["id"]) is not None:
            return False
        c, _ = run_config(st, r["id"])
        return c is None or not runner.run_live(c, r["id"])

    def dashboard_ctx() -> dict:
        with State(db_path) as st:
            ids = [r[0] for r in st.db.execute("SELECT id FROM runs ORDER BY id DESC LIMIT 10")]
            runs = [{**st.get_run(i), "quotas": st.quota_status(i)} for i in ids]
            for r in runs:
                r["duration"] = progress.duration(r["started"], r["finished"])
                # pause/resume only for a run this server controls and is not stopping
                ctrl = runner.live_info(r["id"]) if r["finished"] is None else None
                r["action"] = "continue" if ctrl is None and can_continue(st, r) else ""
                if ctrl and not ctrl["stopping"] and r["status"] in ACTIVE_RUN_STATUSES:
                    r["action"] = "resume" if r["status"] == "paused" or ctrl["paused"] else "pause"
            active_ids = [r[0] for r in st.db.execute(
                "SELECT id FROM runs WHERE status IN ('running', 'paused') ORDER BY id DESC")]
            active_rows = [{**st.get_run(i), "quotas": st.quota_status(i)} for i in active_ids]
            # counted in the database: this runs for every update of the page, and the library grows
            counts = dict(st.db.execute("SELECT state, COUNT(*) FROM novels GROUP BY state").fetchall())
            try:
                by_language = language_configs(config_path or "config.yaml")
            except Exception:  # noqa: BLE001 - the quota names still tell the language
                by_language = {}
            cfgs = list(by_language.values())

            def retryable(run_id: int, lang: str) -> bool:
                """Whether asking this run for its failed books again would find any."""
                cfg = by_language.get(lang)
                return cfg is not None and bool(runner.failed_books(st, cfg, run_id))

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
                    "left": ctrl is None and can_continue(st, r),   # paused, and nothing runs it now
                    "idle": is_idle(st, r),
                    "sites": (ctrl or {}).get("sites") or st.run_sites(r["id"]),
                    "retryable": retryable(r["id"], lang),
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
                    "retryable": bool(r["finished"]) and retryable(r["id"], lang),
                })
            latest = runs[0] if runs else None
            failed_books = _failed_books(st, by_language)
        return {
            "failed_books": failed_books,
            "now": time.strftime("%H:%M:%S"),
            "latest": latest,
            "runs": runs,
            "counts": sorted(counts.items()),
            "inbox": counts.get("inbox", 0),
            "groups": groups,
            "active_runs": active_runs,
        }

    @app.get("/dashboard")
    def dashboard(request: Request):
        from ..ai_review import make_client
        return page(request, "dashboard.html", {**dashboard_ctx(), "no_ai_key": make_client() is None})

    @app.get("/dashboard/events")
    async def dashboard_events(poll_seconds: float = 2.0):
        """Server-sent events: the live part of the dashboard, re-sent whenever it changes while
        a run is active (running or paused). With no active run the stream ends after one event
        and the browser reconnects after `retry` ms, so a run started later is picked up too."""
        if not math.isfinite(poll_seconds):
            poll_seconds = 2.0
        poll_seconds = max(MIN_POLL_SECONDS, min(poll_seconds, MAX_POLL_SECONDS))

        def build(watch: Watch, seen):
            """(what was looked at, the page's live part and whether a run is going); None for the
            page when nothing changed since `seen`. The signature is taken first: a change made
            while the page is built shows in the next one."""
            sig = watch.signature()
            if sig == seen:
                return sig, None
            ctx = dashboard_ctx()
            return sig, (templates.get_template("_dashboard_live.html").render(ctx), bool(ctx["active_runs"]))

        async def stream():
            last, seen, going = None, None, True
            watch = Watch(db_path, config_path)
            try:
                yield "retry: 5000\n\n"
                while True:
                    seen, built = await asyncio.to_thread(build, watch, seen)
                    changed = ""
                    if built is not None:
                        html, going = built
                        if html != last:
                            changed = "event: dashboard\n" + "".join(f"data: {line}\n" for line in html.splitlines()) + "\n"
                        last = html
                    # the tick is sent also when nothing changed: it shows that the page is still live
                    yield changed + f"event: tick\ndata: {time.strftime('%H:%M:%S')}\n\n"
                    if not going:
                        return
                    await asyncio.sleep(poll_seconds)
            finally:
                watch.close()
        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache"})

    @app.get("/help")
    def help_page(request: Request):
        """How to use the app: docs/guide without the installing and the command line."""
        return page(request, "help.html", {})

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
        total_text = _one(form, "total")
        total = _int(total_text)
        if total_text and (not total or total > MOST_BOOKS):
            return _back_run(lang, f"enter a whole number from 1 to {MOST_BOOKS} as the total")
        quotas, shared = {}, []
        for cat in dict.fromkeys(form.get("cat", [])):
            if cat not in c.categories:
                return _back_run(lang, f"category '{cat}' does not belong to {lang_label}")
            text = _one(form, f"n_{cat}")
            if total and not text:
                shared.append(cat)
                continue
            n = _int(text)
            if not n:
                return _back_run(lang, f"enter a whole number above 0 for {cat}" + ("" if total else ", or a total"))
            quotas[cat] = n
        if not quotas and not shared:
            return _back_run(lang, empty_err)
        if total:
            try:
                quotas = runner.share_out(total, quotas, dict.fromkeys(shared, 0))
            except ValueError as e:
                return _back_run(lang, str(e))
        sites = list(dict.fromkeys(form.get("site", [])))
        if c.sites:
            for site in sites:
                if site not in c.sites:
                    return _back_run(lang, f"site '{site}' does not belong to {lang_label}")
        try:
            run_starter(db_path, target_cfg, quotas, sites, *_batch_args(form), **({"shared": shared} if shared else {}))
        except Exception as e:  # noqa: BLE001 - shown to the user
            return _back_run(lang, f"could not start the run: {e}")
        return _back("/dashboard", msg=msg_prefix + (f"{total} in all: " if shared else "") + ", ".join(f"{cat} {n}" for cat, n in quotas.items()))

    @app.post("/run/ru")
    def run_start_ru(body: bytes = Depends(posted)):
        """A run for Russian books: reviewed on author.today, downloaded from a free site."""
        return _start_run(_form(body), forced_lang="ru")

    @app.post("/run")
    def run_start(body: bytes = Depends(posted)):
        return _start_run(_form(body))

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
            if runner.get_control(run_id) is not None:
                if r["status"] != "paused" or not runner.resume_run(run_id, st):
                    return _back("/dashboard", err=f"run #{run_id} is not paused")
                return _back("/dashboard", msg=f"resumed run #{run_id}")
            # nothing runs it any more: it ended, or the app was closed
            c, path = run_config(st, run_id)
            left, sites = runner.missing(st, run_id), st.run_sites(run_id)
            if not left:
                return _back("/dashboard", err=f"run #{run_id} already has all its books")
            if not can_continue(st, r):
                return _back("/dashboard", err=f"run #{run_id} cannot be continued now: "
                             + ("its config cannot be loaded" if c is None else "it is going already"))
        try:
            run_starter(db_path, path, left, sites, resume_id=run_id)
        except Exception as e:  # noqa: BLE001 - shown to the user
            return _back("/dashboard", err=f"could not continue run #{run_id}: {e}")
        return _back("/dashboard", msg=f"run #{run_id} continues: "
                     + ", ".join(f"{n} more {cat}" for cat, n in left.items()))

    @app.get("/run/{run_id}/edit")
    def run_edit_form(request: Request, run_id: int):
        with State(db_path) as st:
            r = st.get_run(run_id)
            if r is None:
                return _back("/dashboard", err=f"run #{run_id} not found")
            if r["status"] == "finished":
                return _back("/dashboard", err=f"run #{run_id} is finished: it has all its books")
            c, path = run_config(st, run_id)
            if c is None:
                return _back("/dashboard", err=f"run #{run_id} cannot be changed: {path.name} cannot be loaded")
            way, quotas = runner.on_the_way(st, c, run_id), st.quota_status(run_id)
            lang, shared = runner_language(st, run_id, [c]), st.shared_categories(run_id)
        cats = [{"name": k, "got": got, "wanted": wanted, "way": way.get(k, 0), "accepted": got + way.get(k, 0),
                 "shared": k in shared, "in": k in quotas,
                 "default": c.default_quota.get(k, {"en": 5, "ru": 3}[lang])}
                for k in dict.fromkeys([*quotas, *c.categories]) for got, wanted in [quotas.get(k, (0, 0))]]
        return page(request, "run_edit.html", {
            "run": r, "label": {"en": "English", "ru": "Russian"}[lang], "most": MOST_BOOKS,
            "total": sum(w for _, w in quotas.values()) if shared else "",
            "going": runner.get_control(run_id) is not None,
            "cats": cats, "run_config": {lang: {"categories": cats}}})

    @app.post("/run/{run_id}/edit")
    def run_edit(run_id: int, body: bytes = Depends(posted)):
        """Change the numbers of an unfinished run, add categories to it or take some out."""
        form = _form(body)
        back = f"/run/{run_id}/edit"
        changes: dict[str, int | None] = {}
        total_text, ticked = _one(form, "total"), form.get("cat", [])
        total = _int(total_text)
        if total_text and (not total or total > MOST_BOOKS):
            return _back(back, err=f"enter a whole number from 1 to {MOST_BOOKS} as the total")
        for key in form:
            if not key.startswith("was_"):
                continue
            cat, was = key[4:], _one(form, key)       # "out", "share" or its number when the page was opened
            text = _one(form, f"n_{cat}")
            if text and (_int(text) is None or _int(text) > MOST_BOOKS):
                return _back(back, err=f"enter a whole number from 0 to {MOST_BOOKS} for {cat}")
            # a number is enough to add a category; without the tick one of the run is taken out
            if text and (cat in ticked or was == "out"):
                now = text
            else:
                now = "share" if cat in ticked else "out"
            now = "out" if now.isdigit() and not int(now) else now
            if now == "share" and not total:
                return _back(back, err=f"enter a number for {cat}, or a total for the run")
            if now != was:   # only what you changed: the run may have moved on meanwhile
                changes[cat] = {"share": None, "out": 0}.get(now, _int(now))
        if total_text == _one(form, "was_total"):
            total = None
        with State(db_path) as st:
            if st.get_run(run_id) is None:
                return _back("/dashboard", err=f"run #{run_id} not found")
            c, path = run_config(st, run_id)
            if c is None:
                return _back("/dashboard", err=f"run #{run_id} cannot be changed: {path.name} cannot be loaded")
            try:
                text = runner.edit_run(st, c, run_id, changes, total)
            except ValueError as e:
                return _back(back, err=str(e))
        return _back("/dashboard", msg=f"run #{run_id} changed: {text}" if text else f"run #{run_id}: nothing was changed")

    def failed_of(run_id: int, doing: str):
        """(config, its path, the run's failed books, None), or why nothing can be done with them now."""
        with State(db_path) as st:
            if st.get_run(run_id) is None:
                return None, None, [], f"run #{run_id} not found"
            c, path = run_config(st, run_id)
            ctrl = runner.get_control(run_id)
            if c is None or (ctrl is None and runner.run_live(c, run_id)):
                return None, None, [], (f"the failed books cannot be {doing} now: "
                                        + ("the config cannot be loaded" if c is None else "another process works on it"))
            if ctrl is not None and ctrl.is_stopped():
                return None, None, [], f"run #{run_id} is stopping: try again when it has stopped"
            ids = runner.failed_books(st, c, run_id)
        if not ids:
            return None, None, [], f"run #{run_id} has no failed books that can be {doing} now"
        return c, path, ids, None

    def go_on(run_id: int, path, **retry) -> str | None:
        """Continue a run that nothing works on; says why when it cannot."""
        with State(db_path) as st:
            sites, left = st.run_sites(run_id), runner.missing(st, run_id)
        try:
            run_starter(db_path, path, left, sites, resume_id=run_id, **retry)
        except Exception as e:  # noqa: BLE001 - shown to the user
            return f"could not continue run #{run_id}: {e}"
        return None

    def count_books(n: int) -> str:
        return f"{n} failed book{'s' if n > 1 else ''}"

    @app.post("/run/{run_id}/retry-failed")
    def retry_failed(run_id: int):
        """Put the failed books back into a run, on top of its numbers, whether it is going or over."""
        _, path, ids, why = failed_of(run_id, "tried")
        if why:
            return _back("/dashboard", err=why)
        ctrl = runner.get_control(run_id)
        if ctrl is not None:
            ctrl.request_retry(ids)
            return _back("/dashboard",
                         msg=f"run #{run_id} tries {count_books(len(ids))} again when its other books are done")
        why = go_on(run_id, path, retry=ids)
        if why:
            return _back("/dashboard", err=why)
        return _back("/dashboard", msg=f"run #{run_id} goes on and tries {count_books(len(ids))} again")

    @app.post("/run/{run_id}/replace-failed")
    def replace_failed(run_id: int):
        """Give up on the failed books and have the run look for new ones in their place."""
        c, path, ids, why = failed_of(run_id, "replaced")
        if why:
            return _back("/dashboard", err=why)
        going = runner.get_control(run_id) is not None
        with State(db_path) as st:
            n = runner.replace_failed(st, c, run_id, ids)
        if not n:
            return _back("/dashboard", err=f"run #{run_id}: its failed books are being downloaded right now")
        if not going:
            why = go_on(run_id, path)
            if why:
                return _back("/dashboard", err=f"{why}. The {count_books(n)} will be replaced when you press Continue")
        return _back("/dashboard", msg=f"run #{run_id} looks for new books in place of {count_books(n)}")

    @app.post("/run/{run_id}/stop")
    def stop_run_route(run_id: int):
        with State(db_path) as st:
            r = st.get_run(run_id)
            if r is None:
                return _back("/dashboard", err=f"run #{run_id} not found")
            if r["finished"] is not None or r["status"] not in ACTIVE_RUN_STATUSES:
                return _back("/dashboard", err=f"run #{run_id} is not active")
            if is_idle(st, r) and not runner.missing(st, run_id):
                st.finish_run(run_id, "finished", "it had all its books")
                return _back("/dashboard", msg=f"run #{run_id} is finished: it has all its books")
            if runner.get_control(run_id) is None and can_continue(st, r):
                st.finish_run(run_id, "stopped", "stopped while it was paused")
                return _back("/dashboard", msg=f"stopped run #{run_id}")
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
            incomplete = [{**c, "missing": lacks} for c in st.cycles() if c["state"] in ("inbox", "read")
                          and c["file_path"] and (lacks := cycle_store.missing(c["parts"]))]
        for b in books:       # stored urls have no scheme: put https:// back, never link other schemes
            u = fetch_url(b)
            if b["cycle"]:
                u = "https://" + b["url"]
            b["link"] = u if urlsplit(u).scheme in ("http", "https") else ""
        return page(request, "manual.html", {"books": books, "incomplete": incomplete,
                                             "job": app.state.jobs.job if app.state.jobs.job
                                             and app.state.jobs.job.kind == "cycle" else None})

    @app.post("/manual/dismiss-missing")
    def dismiss_missing(body: bytes = Depends(posted)):
        """You do not want the missing books of these cycles: no list and no check has them any more."""
        ids = [i for i in (_int(x) for x in _form(body).get("id", [])) if i is not None]
        if not ids:
            return _back("/manual", err="tick at least one cycle")
        n = 0
        with State(db_path) as st:
            for nid in ids:
                for p in cycle_store.missing(st.cycle_parts(nid)):
                    st.update_part(nid, p["url"], skip=1)
                    n += 1
        return _back("/manual", msg=f"missing books dismissed: {n}")

    @app.post("/manual/dismiss")
    def manual_dismiss(body: bytes = Depends(posted)):
        ids = [i for i in (_int(x) for x in _form(body).get("id", [])) if i is not None]
        if not ids:
            return _back("/manual", err="tick at least one book")
        done = 0
        with State(db_path) as st:
            for nid in ids:
                n = st.get_novel(nid)
                if n and n["state"] == "approved" and not n["file_path"] and st.get_stage(nid, "manual"):
                    st.set_state(nid, "rejected", "manual list: dismissed by user", by_user=True)
                    done += 1
        return _back("/manual", msg=f"dismissed: {done}")

    def _multipart_fields(content_type: str, body: bytes) -> tuple[list[tuple[str, bytes]], dict[str, str]]:
        """Extract the (filename, bytes) of the 'file' parts and text form fields from multipart/form-data."""
        if not content_type.lower().startswith("multipart/form-data"):
            return [], {}
        header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1", "replace")
        msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(header + body)
        uploaded: list[tuple[str, bytes]] = []
        fields: dict[str, str] = {}
        for part in msg.iter_parts():
            if part.get_content_disposition() != "form-data":
                continue
            name = part.get_param("name", header="content-disposition")
            if name == "file":
                uploaded.append(((part.get_filename() or "").strip(), part.get_payload(decode=True) or b""))
            elif isinstance(name, str) and name:
                payload = part.get_payload(decode=True) or b""
                fields[name] = payload.decode("utf-8", "replace").strip()
        return uploaded, fields

    def import_cycle_files(novel_id: int, uploaded: list[tuple[str, bytes]], raw_batch: str, back: str):
        """Add uploaded books to a cycle's folder. Each is matched with a missing book of the cycle by
        its title or number; one that cannot be is kept under its own name."""
        from .. import cycles, fb2
        bad = []
        try:
            c = cfg()
            cfgs = list(configs_by_language(config_path).values()) or [c]
            with State(db_path) as st, tempfile.TemporaryDirectory(prefix="novel-import-") as tmp:
                novel = st.get_novel(novel_id)
                lang = library.book_language(st, novel, cfgs)
                bid = _int(raw_batch) if raw_batch and raw_batch != "hand" else None
                if raw_batch == "hand":
                    bid = library.named_batch(st, lang, library.HAND_BATCH)["id"]
                elif raw_batch and (bid is None or (st.get_batch(bid) or {}).get("language") != lang):
                    return _back(back, err="choose a valid run for this cycle's language")
                files, names = [], []
                for i, (filename, data) in enumerate(uploaded):
                    epub, stem = Path(tmp) / f"{i}.epub", re.sub(r"(?i)(\.fb2)?\.(epub|fb2|zip)$", "", Path(filename).name)
                    try:
                        if fb2.is_valid_epub(data):
                            epub.write_bytes(data)
                        elif len(data) <= fb2.MAX_BOOK_BYTES and Path(filename).suffix.lower() in (".fb2", ".zip"):
                            fb2.fb2_to_epub(data, epub, fallback_title=stem, fallback_author=novel["author"] or "")
                        else:
                            raise fb2.Fb2Error("not a book")
                        title = library.read_epub_meta(epub)[0]
                    except (fb2.Fb2Error, LibraryError):
                        bad.append(filename or f"file {i + 1}")
                        continue
                    files.append((stem, epub))
                    names.append([title, stem])
                if not files:
                    return _back(back, err="choose valid .epub, .fb2, or .fb2.zip files")
                parts = [p for p in st.cycle_parts(novel_id) if not p["file_name"]]
                found = cycles.match_files(names, parts, novel["title"])
                extra: dict[str, Path] = {}
                for i, (stem, epub) in enumerate(files):
                    if i not in found:
                        name, n = stem or "book", 2
                        while name in extra:
                            name, n = f"{stem} ({n})", n + 1
                        extra[name] = epub
                library.add_cycle_files(st, c, novel_id, cycles.Fetched({url: files[i][1] for i, url in found.items()}),
                                        cfgs=cfgs, batch_id=bid, extra=extra)
                st.clear_stages(novel_id, ["manual", "error"])
                st.drop_pending(novel_id)
        except (LibraryError, fb2.Fb2Error, OSError) as e:
            return _back(back, err=f"could not import the files: {e}")
        msg = f"imported {len(files)} book{'s' if len(files) != 1 else ''}"
        if extra:
            msg += f"; not recognised as a book of the cycle, kept in its folder: {', '.join(extra)}"
        return _back(back, msg=msg, err=f"not a valid book file: {', '.join(bad)}" if bad else "")

    @app.post("/novel/{novel_id}/import")
    def import_book_file(request: Request, novel_id: int, body: bytes | None = Depends(uploaded)):
        """Attach a manually downloaded .epub, .fb2, or .fb2.zip file to this book and move it to the inbox;
        a book on the read list stays there."""
        from .. import fb2
        back = f"/novel/{novel_id}"
        with State(db_path) as st:
            is_cycle = bool((st.get_novel(novel_id) or {}).get("cycle"))
        limit = fb2.MAX_BOOK_BYTES * (CYCLE_UPLOAD if is_cycle else 1) + 1024 * 1024
        too_large = "the files are too large together: import them in several goes" if is_cycle else "file is too large"
        if body is None or len(body) > limit:
            return _back(back, err=too_large)
        uploaded, fields = _multipart_fields(request.headers.get("content-type", ""), body)
        if not uploaded or not any(name or data for name, data in uploaded):
            return _back(back, err="choose a file to import")
        if is_cycle:
            return import_cycle_files(novel_id, uploaded, fields.get("batch_id", ""), back)
        filename, data = uploaded[0]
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
                        return _back(back, err="choose a valid run for this book's language")
                with tempfile.TemporaryDirectory(prefix="novel-import-") as tmp:
                    tmp_epub = Path(tmp) / "book.epub"
                    if fb2.is_valid_epub(data):
                        tmp_epub.write_bytes(data)
                    elif Path(filename).suffix.lower() in (".fb2", ".zip"):
                        fb2.fb2_to_epub(data, tmp_epub, fallback_title=novel["title"],
                                        fallback_author=novel["author"] or "")
                    else:
                        return _back(back, err="choose a valid .epub, .fb2, or .fb2.zip file")
                    if novel["state"] == "read":
                        library.add_read_file(st, c, novel_id, tmp_epub, cfgs=cfgs)
                        st.clear_stages(novel_id, ["manual", "error"])
                        return _back(back, msg="imported to the read folder")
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

        def card(n):
            scores = st.get_scores(n["id"])
            return {**n, "score": scores[-1] if scores else None,
                    "stages": pipeline_stages(st, n),
                    "file_name": os.path.basename(n["file_path"] or ""),
                    "language": library.book_language(st, n, cfgs),
                    "rejection": st.rejection_of(n["id"]) if n["state"] == "discarded" else None}
        return {"inbox": [card(n) for n in st.all_novels("inbox")],
                "discarded": [card(n) for n in st.all_novels("discarded")],
                "favorites": st.favorite_ids()}

    @app.get("/inbox")
    def inbox(request: Request):
        with State(db_path) as st:
            ctx = _inbox_ctx(st)
            lang, ctx["inbox"] = only_lang(request, st, ctx["inbox"])
            ctx["discarded"] = only_lang(request, st, ctx["discarded"])[1]
            chosen, bar, ctx["inbox"] = only_batch(request, st, ctx["inbox"], lang, also=ctx["discarded"])
            if chosen:
                ctx["discarded"] = [n for n in ctx["discarded"] if n.get("batch_id") == chosen]
            names = batch_names(st)
            langs = {b["id"]: b["language"] for b in st.batches()}
        return page(request, "inbox.html", {**ctx, "lang": lang, "batches": bar, "batch": chosen,
                                            "batch_names": names, "batch_langs": langs})

    @app.post("/inbox/action")
    def inbox_action(request: Request, body: bytes = Depends(posted)):
        form = _form(body)
        act = _one(form, "action")
        ids = [i for i in (_int(x) for x in form.get("id", [])) if i is not None]
        if act not in ("favorite", "unfavorite", "discard", "open", "undo", "read", "unread") or not ids:
            return _back("/inbox", err="choose an action and at least one book")
        done, errors = 0, []
        back = safe_next(_one(form, "next"), default="/inbox")
        drop_favorite = _one(form, "drop_favorite") == "yes"
        if act == "discard" and not drop_favorite:
            with State(db_path) as st:   # one favorite among them: nothing is deleted until you say
                favorite = [st.get_novel(i) for i in sorted(st.favorite_ids() & set(ids))]
            if favorite:
                return page(request, "confirm_delete_favorite.html",
                            {"favorites": favorite, "ids": ids, "back": back})
        try:
            c = cfg()
            cfgs = list(configs_by_language(config_path).values()) or [c]
            with State(db_path) as st:
                for nid in ids:
                    try:
                        if act == "favorite":
                            library.add_favorite(st, nid)
                        elif act == "unfavorite":
                            st.remove_favorite(nid)
                        elif act == "discard":
                            library.discard(st, c, nid, cfgs=cfgs, drop_favorite=drop_favorite)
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
                                library.check_library_file(c, novel, must_exist=True, cfgs=cfgs)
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
        label = {"read": "marked as read", "unread": "taken off the read list",
                 "favorite": "added to favorites", "unfavorite": "removed from favorites"}.get(act, act)
        return _back(back, msg=f"{label}: {done} done" if done else "", err="; ".join(errors))

    @app.get("/read")
    def read_list(request: Request):
        with State(db_path) as st:
            books = [{**n, "score": (st.get_scores(n["id"]) or [None])[-1],
                      "file_name": os.path.basename(n["file_path"] or ""),
                      "can_download": read_downloads.can_download(n),
                      "downloading": app.state.read_jobs.waiting(n["id"])}
                     for n in st.all_novels("read")]
            favorite_ids = st.favorite_ids()
            lang, books = only_lang(request, st, books)
            chosen, bar, books = only_batch(request, st, books, lang)
            names = batch_names(st)
        return page(request, "read.html", {"books": books, "favorites": favorite_ids, "lang": lang, "batches": bar,
                                           "batch": chosen, "batch_names": names,
                                           "job": app.state.read_jobs.job, "job_url": "/read/job"})

    @app.get("/inbox/delete-discarded")
    def delete_confirm(request: Request):
        with State(db_path) as st:
            files = [n for n in st.all_novels("discarded") if n["file_path"]]
        return page(request, "delete_discarded.html", {"files": files})

    @app.post("/inbox/delete-discarded")
    def delete_discarded(body: bytes = Depends(posted)):
        if _one(_form(body), "confirm") != "yes":
            return _back("/inbox", err="deletion not confirmed")
        try:
            c = cfg()
            cfgs = list(configs_by_language(config_path).values()) or [c]
            with State(db_path) as st:
                n = library.delete_discarded(st, c, cfgs=cfgs)
        except (LibraryError, OSError) as e:
            return _back("/inbox", err=str(e))
        return _back("/inbox", msg=f"deleted {n} discarded files")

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
            favorite_ids = st.favorite_ids()
            batches_by_lang = {
                "en": [b for b in all_batches if b["language"] == "en"],
                "ru": [b for b in all_batches if b["language"] == "ru"],
            }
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
            for bid in shown_ids:
                for n in st.novels_in_batch(bid):
                    if n["state"] == "read":
                        continue
                    novel_stages = stages_by_novel.get(n["id"], [])
                    if (n["state"] == "approved" and not n["file_path"]
                            and any(s["stage"] == "manual" for s in novel_stages)):
                        continue
                    bucket = grouped[n["batch_id"]]
                    score = latest_scores.get(n["id"])
                    if n["state"] == "inbox":
                        bucket["inbox"].append({
                            **n,
                            "score": score,
                            "stages": pipeline_stages(st, n),
                            "file_name": os.path.basename(n["file_path"] or ""),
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
                    "has_selectable_inbox": bool(g["inbox"]),
                    "discarded_books": g["discarded"],
                    "other_books": g["other"],
                    "total": total,
                    "busy": runner.batch_busy(st, b["id"]),
                    "move_targets": [t for t in batches_by_lang.get(b["language"], []) if t["id"] != b["id"]],
                    "back_url": _batches_url(lang, b["id"]),
                })

        return page(request, "batches.html", {
            "batches": batch_views,
            "favorites": favorite_ids,
            "lang": lang,
            "open_batch": open_batch,
        })

    @app.post("/batches/create")
    def batch_create(body: bytes = Depends(posted)):
        form = _form(body)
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
        return _back(_batches_url(filter_lang, open_id), msg="run folder created")

    @app.post("/batches/{batch_id}/rename")
    def batch_rename(batch_id: int, body: bytes = Depends(posted)):
        form = _form(body)
        back = safe_next(_one(form, "next"), default="/batches")
        try:
            with State(db_path) as st:
                if runner.batch_busy(st, batch_id):
                    raise LibraryError("this run is still working; rename it when it has finished")
                library.rename_batch(st, cfg(), batch_id, _one(form, "name"))
        except (LibraryError, OSError) as e:
            return _back(back, err=str(e))
        return _back(back, msg="run renamed")

    @app.post("/batches/{batch_id}/delete")
    def batch_delete(batch_id: int, body: bytes = Depends(posted)):
        form = _form(body)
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
        return _back(clean_back, msg="run deleted")

    @app.post("/batches/move")
    def batch_move_books(body: bytes = Depends(posted)):
        form = _form(body)
        back = safe_next(_one(form, "next"), default="/batches")
        ids = [i for i in (_int(x) for x in form.get("id", [])) if i is not None]
        target_batch_id = _int(_one(form, "target_batch"))
        if not ids or target_batch_id is None:
            return _back(back, err="choose a book and a target run")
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
        return _back(back, msg=f"moved to run: {done} done" if done else "", err="; ".join(errors))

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
    def duplicates_resolve(body: bytes = Depends(posted)):
        form = _form(body)
        a, b, answer = _int(_one(form, "a")), _int(_one(form, "b")), _one(form, "answer")
        if a is None or b is None or answer not in ("same", "different"):
            return _back("/duplicates", err="invalid answer")
        try:
            with State(db_path) as st:
                if st.get_novel(a) is None or st.get_novel(b) is None:
                    raise LibraryError("no such novel")
                if answer == "same" and st.get_favorite(max(a, b)) and st.get_novel(max(a, b))["state"] == "inbox":
                    title = st.get_novel(max(a, b))["title"]
                    raise LibraryError(f"'{title}' is in Favorites: this would delete it. Remove it from "
                                       "Favorites first, or delete it there.")
                st.link_duplicates(a, b, answer)
                if answer == "same":
                    newer, older = max(a, b), min(a, b)
                    novel = st.get_novel(newer)
                    if novel["state"] == "inbox":
                        c = cfg()
                        cfgs = list(configs_by_language(config_path).values()) or [c]
                        library.discard(st, c, newer, cfgs=cfgs)
                    elif novel["state"] in _NEWER_REJECTABLE:
                        st.set_state(newer, "rejected", reason=f"duplicate of #{older}", by_user=True)
        except (LibraryError, OSError) as e:
            return _back("/duplicates", err=str(e))
        return _back("/duplicates", msg=f"recorded: {answer}")
