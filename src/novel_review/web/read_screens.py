"""Downloading the files of read books that have none, with its progress. The list itself is in
run_screens."""
from __future__ import annotations

from fastapi import Depends, FastAPI, Request
from fastapi.responses import RedirectResponse

from .. import engine, read_downloads
from ..state import State
from .run_screens import _back, _form, _int, _one, configs_by_language, posted, safe_next


def register(app: FastAPI, templates, db_path, config_path, download_fn=None) -> None:
    jobs = app.state.read_jobs

    def start(ids: list[int]) -> str:
        """Queue the books; returns why it could not, or ''."""
        cfgs = configs_by_language(config_path)
        if not cfgs:
            return "cannot load config"
        jobs.add(db_path, cfgs, ids, download_fn or engine.download)
        return ""

    app.state.download_read = start

    @app.get("/read/job")
    def job_status(request: Request):
        """HTMX partial polled while downloads are going; reloads the page when done."""
        headers = {} if jobs.running() else {"HX-Refresh": "true"}
        return templates.TemplateResponse(request, "_favorites_job.html",
                                          {"job": jobs.job, "job_url": "/read/job"}, headers=headers)

    @app.post("/read/download")
    def download(body: bytes = Depends(posted)):
        """The chosen books, or with none chosen every read book that has no file."""
        form = _form(body)
        back = safe_next(_one(form, "next"), default="/read")
        chosen = {_int(x) for x in form.get("id", [])}
        with State(db_path) as st:
            ids = [n["id"] for n in st.all_novels("read")
                   if read_downloads.can_download(n) and (not chosen or n["id"] in chosen)]
        if not ids:
            return _back(back, err="no read book to download")
        if err := start(ids):
            return _back(back, err=err)
        return RedirectResponse(back, status_code=303)
