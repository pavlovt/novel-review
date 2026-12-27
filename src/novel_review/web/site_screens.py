"""The Sites part of the configuration page: switch a site off or on, move its books to other
sites, and find new sites."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from urllib.parse import parse_qs

import yaml
from fastapi import FastAPI, Request

from .. import discovery, redirect, site_finder
from ..config import ConfigError, add_site, load_config, set_site_enabled
from ..sources_index import SourceIndex, default_index_path, host_of
from ..state import State
from .config_screens import _config_target, save_config
from .run_screens import _back


def site_table(cfg, state: State) -> list[dict]:
    """The sites of a config, those in use first, with how many books still need each."""
    return [{"host": h, "on": on, "adapter": s.adapter, "books": len(redirect.books_of(state, h))}
            for group, on in ((cfg.sites, True), (cfg.off_sites, False)) for h, s in group.items()]


def _genre(cfg) -> str:
    return next((c.genres[0] for c in cfg.categories.values() if c.genres), "Fantasy")


def register_sites(app: FastAPI, templates, db_path, config_path, check_fn: Callable = site_finder.check,
                   find_fn: Callable | None = None) -> None:
    cpath = Path(config_path or "config.yaml")
    jobs = app.state.site_jobs = site_finder.SiteJobs()

    async def target(request: Request) -> tuple[str, Path, str, dict]:
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        lang, path = _config_target(cpath, (form.get("lang") or [""])[0])
        return lang, path, (form.get("host") or [""])[0].strip().lower(), form

    def back(lang: str, msg: str = "", err: str = ""):
        return _back(f"/config?lang={lang}", msg=msg, err=err)

    def start_move(lang: str, path: Path, host: str) -> bool:
        def work(job) -> None:
            cfg = load_config(path)
            with State(db_path) as st:
                books = redirect.books_of(st, host)
                job.total = len(books)
                for row in books:
                    if job.stopping.is_set():
                        break
                    job.current = row["title"]
                    job.messages.append(redirect.redirect(st, cfg, row, find_fn))
                    job.done += 1
        return jobs.start("move", lang, work)

    @app.post("/config/sites/switch")
    async def switch(request: Request):
        """Switch a site off or on; `move` also moves its books to the other sites."""
        lang, path, host, form = await target(request)
        on, moving = (form.get("on") or [""])[0] == "1", bool(form.get("move"))
        if moving and jobs.running():
            return back(lang, err="wait until the site search or move that is going has finished")
        try:
            save_config(path, set_site_enabled(path.read_text(encoding="utf-8"), host, on))
        except (ConfigError, OSError, yaml.YAMLError) as e:
            return back(lang, err=f"could not change {host}: {e}")
        if moving:
            start_move(lang, path, host)
            return back(lang, msg=f"{host} is off; its books are being moved")
        return back(lang, msg=f"{host} is {'on' if on else 'off'}; this counts from the next run")

    @app.post("/config/sites/move")
    async def move_books(request: Request):
        lang, path, host, _ = await target(request)
        if not start_move(lang, path, host):
            return back(lang, err="wait until the site search or move that is going has finished")
        return back(lang)

    @app.post("/config/sites/find")
    async def find(request: Request):
        """Test the sites lncrawl knows (or, with `mine`, the ones in the config)."""
        lang, path, _, form = await target(request)
        try:
            cfg = load_config(path)
            if form.get("mine"):
                tests = {h: (s.adapter,) for h, s in (cfg.sites | cfg.off_sites).items()
                         if s.adapter and discovery.LAYOUTS[s.adapter].search or s.adapter == "novelcool"}
            else:
                index = cfg.lncrawl_index or default_index_path()
                if not index:
                    return back(lang, err="lncrawl's list of sites was not found; set lncrawl_index in the config")
                known = {*cfg.sites, *cfg.off_sites}
                tests = {h: site_finder.SHARED["en"] for h in
                         site_finder.candidates(SourceIndex.load(index), "en", known)} if lang == "en" else {}
        except (ConfigError, OSError, ValueError, yaml.YAMLError) as e:
            return back(lang, err=str(e))
        if not tests:
            return back(lang, err="there is nothing to test for this language")
        if not jobs.start("check" if form.get("mine") else "find", lang,
                          lambda job: site_finder.test_all(job, tests, _genre(cfg), check_fn)):
            return back(lang, err="wait until the site search or move that is going has finished")
        return back(lang)

    @app.post("/config/sites/stop")
    async def stop(request: Request):
        lang, *_ = await target(request)
        if jobs.running():
            jobs.job.stopping.set()
        return back(lang)

    @app.post("/config/sites/add")
    async def add(request: Request):
        """Add a site that the search found; only those can be added here."""
        lang, path, host, _ = await target(request)
        found = next((r for r in (jobs.job.found if jobs.job else []) if r.host == host), None)
        if found is None:
            return back(lang, err=f"{host or 'the site'} is not among the sites found; search again")
        try:
            cfg = load_config(path)
            if host_of(host) in {host_of(h) for h in (*cfg.sites, *cfg.off_sites)}:
                return back(lang, err=f"{host} is already in the configuration")
            save_config(path, add_site(path.read_text(encoding="utf-8"), host, found.adapter))
        except (ConfigError, OSError, yaml.YAMLError) as e:
            return back(lang, err=f"could not add {host}: {e}")
        return back(lang, msg=f"{host} added; the next run uses it")

    @app.get("/config/sites/job")
    def job_status(request: Request):
        """HTMX partial, polled while something is going; the page reloads when it is done."""
        ctx = {"site_job": jobs.job, "lang": jobs.job.language if jobs.job else "en", "added": set()}
        return templates.TemplateResponse(request, "_site_job.html", ctx,
                                          headers={} if jobs.running() else {"HX-Refresh": "true"})
