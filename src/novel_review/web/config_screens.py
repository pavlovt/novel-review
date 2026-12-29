"""Screens for configuration: add a URL, edit the configuration (with the lncrawl site list)."""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from urllib.parse import parse_qs

import yaml
from fastapi import Depends, FastAPI, Request

from ..adding import adapter_for, queue_url
from ..config import ConfigError, parse_config, update_ui_yaml
from ..sources_index import SourceIndex
from ..state import State
from .run_screens import _back, configs_by_language, posted


def _config_target(cpath: Path, raw_lang: str | None) -> tuple[str, Path]:
    lang = "ru" if raw_lang == "ru" else "en"
    target = cpath.with_name("config.ru.yaml") if lang == "ru" else cpath
    return lang, target


def save_config(path: Path, text: str, *, expect_language: str | None = None) -> None:
    """Validate `text`, keep the old file as <name>.bak, write atomically. Raises ConfigError."""
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ConfigError(f"invalid YAML: {e}") from e
    cfg = parse_config(raw)
    if expect_language is not None and cfg.language != expect_language:
        raise ConfigError(f"{path.name} must set language: {expect_language}")
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".bak"))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def site_rows(cfg) -> tuple[list[dict], str]:
    """(rows, message). Rows: every lncrawl-supported site and whether we have an adapter."""
    if not cfg.lncrawl_index:
        return [], "Set `lncrawl_index: <path to lncrawl sources/_index.json>` in the config to list sites."
    try:
        idx = SourceIndex.load(cfg.lncrawl_index)
    except (OSError, ValueError) as e:
        return [], f"Cannot read lncrawl index {cfg.lncrawl_index!r}: {e}"
    rows = []
    for s in idx.sources:
        for host in sorted(s.hosts):
            site = cfg.sites.get(host)
            rows.append({"host": host, "language": s.language, "can_search": s.can_search,
                         "has_mtl": s.has_mtl, "disabled": s.is_disabled,
                         "adapter": site.adapter if site else None})
    rows.sort(key=lambda r: (r["adapter"] is None, r["host"]))
    return rows, ""


def register6(app: FastAPI, templates, config_path, db_path, fetch=None) -> None:
    cpath = Path(config_path or "config.yaml")

    def render(request: Request, name: str, ctx: dict):
        q = request.query_params
        ctx = {"msg": q.get("msg", ""), "err": q.get("err", ""), **ctx}
        if name == "config.html":   # My rules is a section of it
            ctx = {**app.state.rules_ctx(), "rmsg": q.get("rmsg", ""), "rerr": q.get("rerr", ""), **ctx}
        return templates.TemplateResponse(request, name, ctx)

    def form(body: bytes) -> dict:
        return parse_qs((body).decode("utf-8", "replace"))

    @app.get("/add")
    def add_form(request: Request):
        return render(request, "add.html", {"url": ""})

    @app.post("/add")
    def add_post(request: Request, body: bytes = Depends(posted)):
        url = ((form(body)).get("url") or [""])[0].strip()
        ctx: dict = {"url": url}
        if not url.lower().startswith(("http://", "https://")):
            ctx["err"] = "enter a full http(s) URL"
            return render(request, "add.html", ctx)
        try:
            # the config that has an adapter for the URL's site (author.today: config.ru.yaml),
            # else config.yaml, whose errors are shown as before
            cfg = next((c for c in configs_by_language(cpath).values() if adapter_for(c, url)), None) \
                or parse_config(yaml.safe_load(cpath.read_text(encoding="utf-8")))
            with State(db_path) as st:
                nid, c = queue_url(st, cfg, url, fetch)
        except Exception as e:  # noqa: BLE001 - fetch/lncrawl failures are shown, not raised
            ctx["err"] = f"could not add: {e}"
            return render(request, "add.html", ctx)
        ctx.update(msg=f"queued #{nid}: {c.title}", url="", added=nid)
        return render(request, "add.html", ctx)

    def config_ctx(text: str) -> dict:
        ctx: dict = {"text": text, "cfg": None, "sites": [], "sites_msg": ""}
        try:
            cfg = parse_config(yaml.safe_load(text))
        except (ConfigError, yaml.YAMLError) as e:
            ctx["load_error"] = str(e)
            return ctx
        ctx["cfg"] = cfg
        from .site_screens import site_table
        with State(db_path) as st:
            ctx["my_sites"] = site_table(cfg, st)
        job = app.state.site_jobs.job
        ctx["site_job"] = job if job and job.language == cfg.language else None
        ctx["added"] = {*cfg.sites, *cfg.off_sites}
        ctx["sites"], ctx["sites_msg"] = site_rows(cfg)
        return ctx

    @app.get("/config")
    def config_get(request: Request):
        lang, target = _config_target(cpath, request.query_params.get("lang"))
        base = {"lang": lang, "filename": target.name}
        if not target.exists():
            msg = (f"{target.name} does not exist yet. Paste a Russian configuration "
                   f"(with language: ru) below and click Save to create it.") if lang == "ru" \
                else f"{target.name} does not exist."
            return render(request, "config.html", {**base, "text": "", "cfg": None, "sites": [],
                                                   "sites_msg": "", "load_error": msg})
        try:
            text = target.read_text(encoding="utf-8")
        except OSError as e:
            return render(request, "config.html", {**base, "text": "", "cfg": None, "sites": [],
                                                   "sites_msg": "", "load_error": str(e)})
        return render(request, "config.html", {**base, **config_ctx(text)})

    @app.post("/config")
    def config_post(request: Request, body: bytes = Depends(posted)):
        data = form(body)
        lang, target = _config_target(cpath, (data.get("lang") or [""])[0])
        base = {"lang": lang, "filename": target.name}
        text = (data.get("yaml") or [""])[0].replace("\r\n", "\n")
        expect = "ru" if lang == "ru" else None
        try:
            save_config(target, text, expect_language=expect)
        except (ConfigError, OSError) as e:
            ctx = config_ctx(target.read_text(encoding="utf-8")) if target.exists() \
                else {"text": "", "cfg": None, "sites": [], "sites_msg": ""}
            ctx.update(**base, text=text, save_error=str(e))
            return render(request, "config.html", ctx)
        return render(request, "config.html", {**base, **config_ctx(text), "msg": "configuration saved"})

    @app.post("/config/ui")
    def config_ui_post(body: bytes = Depends(posted)):
        data = form(body)
        lang, _ = _config_target(cpath, (data.get("lang") or [""])[0])
        show_raw = (data.get("show_inbox") or [""])[0].strip().lower()
        show_inbox = show_raw in ("1", "true", "on", "yes")
        back = f"/config?lang={lang}"
        if not cpath.exists():
            return _back(back, err=f"{cpath.name} does not exist.")
        try:
            text = cpath.read_text(encoding="utf-8")
            updated = update_ui_yaml(text, show_inbox)
            save_config(cpath, updated)
        except (ConfigError, OSError, yaml.YAMLError) as e:
            return _back(back, err=f"could not save UI settings: {e}")
        return _back(back, msg="UI settings saved")
