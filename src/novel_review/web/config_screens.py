"""Screens for configuration: add a URL, edit the configuration (with the lncrawl site list)."""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from urllib.parse import parse_qs

import yaml
from fastapi import FastAPI, Request

from ..adding import adapter_for, queue_url
from ..config import ConfigError, parse_config
from ..sources_index import SourceIndex
from ..state import State
from .run_screens import configs_by_language


def save_config(path: Path, text: str) -> None:
    """Validate `text`, keep the old file as <name>.bak, write atomically. Raises ConfigError."""
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ConfigError(f"invalid YAML: {e}") from e
    parse_config(raw)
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
        return templates.TemplateResponse(request, name, ctx)

    async def form(request: Request) -> dict:
        return parse_qs((await request.body()).decode("utf-8", "replace"))

    @app.get("/add")
    def add_form(request: Request):
        return render(request, "add.html", {"url": ""})

    @app.post("/add")
    async def add_post(request: Request):
        url = ((await form(request)).get("url") or [""])[0].strip()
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
        ctx["sites"], ctx["sites_msg"] = site_rows(cfg)
        return ctx

    @app.get("/config")
    def config_get(request: Request):
        try:
            text = cpath.read_text(encoding="utf-8")
        except OSError as e:
            return render(request, "config.html", {"text": "", "cfg": None, "sites": [],
                                                   "sites_msg": "", "load_error": str(e)})
        return render(request, "config.html", config_ctx(text))

    @app.post("/config")
    async def config_post(request: Request):
        text = ((await form(request)).get("yaml") or [""])[0].replace("\r\n", "\n")
        try:
            save_config(cpath, text)
        except (ConfigError, OSError) as e:
            ctx = config_ctx(cpath.read_text(encoding="utf-8") if cpath.exists() else "")
            ctx.update(text=text, save_error=str(e))
            return render(request, "config.html", ctx)
        return render(request, "config.html", {**config_ctx(text), "msg": "configuration saved"})
