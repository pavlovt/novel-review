"""The Favorites page: the books you like, your categories for them, and the check for new
chapters with its report. Adding and removing a favorite goes through /inbox/action."""
from __future__ import annotations

import os
from urllib.parse import urlencode

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse

from .. import cycle_store, engine, favorites, library
from ..library import LibraryError
from ..state import State
from .run_screens import _back, _form, _int, _one, configs_by_language, safe_next


def category_tree(categories: list[dict]) -> list[dict]:
    """Top categories, each with its subcategories under 'children'."""
    return [{**c, "children": [s for s in categories if s["parent_id"] == c["id"]]}
            for c in categories if c["parent_id"] is None]


def register(app: FastAPI, templates, db_path, config_path, count_fn=None, download_fn=None) -> None:
    count_fn = count_fn or favorites.source_count
    download_fn = download_fn or engine.download
    jobs = app.state.jobs = favorites.Jobs()

    def _url(lang: str = "", category: str = "") -> str:
        query = urlencode({k: v for k, v in (("lang", lang), ("category", category)) if v})
        return "/favorites" + (f"?{query}" if query else "")

    def _view(st: State, request: Request) -> dict:
        lang = request.query_params.get("lang", "")
        lang = lang if lang in ("en", "ru") else ""
        cfgs = list(configs_by_language(config_path).values())
        books = st.favorites()
        if lang:
            books = [b for b in books if library.book_language(st, b, cfgs) == lang]
        categories = st.categories()
        tree = category_tree(categories)
        member = st.categories_by_novel()
        names = {c["id"]: c["name"] for c in categories}
        labels = {c["id"]: c["name"] if c["parent_id"] is None
                  else f"{names[c['parent_id']]} › {c['name']}" for c in categories}
        for b in books:
            if b["cycle"]:
                parts = st.cycle_parts(b["id"])
                b["new_books"] = len(cycle_store.untried(parts))
                b["have_books"] = sum(1 for p in parts if p["file_name"] or p["own_id"])
            b["kind"], b["new"] = favorites.status(b)
            b["category_ids"] = member.get(b["id"], set())
            b["labels"] = sorted((labels[i] for i in b["category_ids"]), key=str.casefold)
            b["has_file"] = bool(b["file_path"]) and os.path.exists(b["file_path"])
        # a category also holds what is in its subcategories
        within = {c["id"]: {c["id"], *(s["id"] for s in c["children"])} for c in tree}
        for c in categories:
            within.setdefault(c["id"], {c["id"]})
        counts = {cid: sum(1 for b in books if b["category_ids"] & ids) for cid, ids in within.items()}
        chosen = request.query_params.get("category", "")
        if chosen == "none":
            shown = [b for b in books if not b["category_ids"]]
        elif (cid := _int(chosen)) in within:
            shown = [b for b in books if b["category_ids"] & within[cid]]
        else:
            chosen, shown = "", books
        report = {kind: [b for b in books if b["kind"] == kind]
                  for kind in ("new", "unknown", "fewer", "error", "current", "unchecked")}
        return {"books": shown, "total": len(books), "cycles": len(favorites.kept_cycles(st)), "tree": tree, "labels": labels,
                "counts": counts, "uncategorised": sum(1 for b in books if not b["category_ids"]),
                "chosen": chosen, "lang": lang, "report": report,
                "checked": max((b["favorite"]["checked"] or "" for b in books), default=""),
                "back": _url(lang, chosen), "link": _url}

    @app.get("/favorites")
    def page(request: Request):
        with State(db_path) as st:
            ctx = _view(st, request)
        q = request.query_params
        return templates.TemplateResponse(request, "favorites.html", {
            **ctx, "job": jobs.job, "msg": q.get("msg", ""), "err": q.get("err", "")})

    @app.get("/favorites/job")
    def job_status(request: Request):
        """HTMX partial polled while a check or a download is going; reloads the page when done."""
        headers = {} if jobs.running() else {"HX-Refresh": "true"}
        return templates.TemplateResponse(request, "_favorites_job.html", {"job": jobs.job},
                                          headers=headers)

    def _start(back: str, kind: str, work) -> RedirectResponse:
        if not jobs.start(kind, work):
            return _back(back, err="a check or download is going already; wait for it to finish")
        return RedirectResponse(back, status_code=303)

    @app.post("/favorites/check")
    async def check(request: Request):
        back = safe_next(_one(_form(await request.body()), "next"), default="/favorites")
        cfgs = configs_by_language(config_path)
        if not cfgs:
            return _back(back, err="cannot load config")
        return _start(back, "check",
                      lambda job: favorites.check_all(job, db_path, cfgs, count_fn, download_fn))

    @app.post("/cycles/check")
    async def check_cycles(request: Request):
        """New books of the chosen cycles; with all=yes also those that were not found before."""
        form = _form(await request.body())
        ids = [i for i in (_int(x) for x in form.get("id", [])) if i is not None]
        back = safe_next(_one(form, "next"), default="/manual")
        cfgs = configs_by_language(config_path)
        if not cfgs or not ids:
            return _back(back, err="choose at least one cycle" if cfgs else "cannot load config")
        return _start(back, "cycle", lambda job: favorites.update_cycles(
            job, db_path, cfgs, ids, count_fn, download_fn, all_missing=_one(form, "all") == "yes"))

    @app.post("/favorites/update")
    async def update(request: Request):
        form = _form(await request.body())
        back = safe_next(_one(form, "next"), default="/favorites")
        ids = [i for i in (_int(x) for x in form.get("id", [])) if i is not None]
        cfgs = configs_by_language(config_path)
        if not cfgs:
            return _back(back, err="cannot load config")
        if not ids:
            return _back(back, err="choose at least one book")
        return _start(back, "update",
                      lambda job: favorites.update_books(job, db_path, cfgs, ids, count_fn, download_fn))

    async def _change(request: Request, fn) -> RedirectResponse:
        form = _form(await request.body())
        back = safe_next(_one(form, "next"), default="/favorites")
        try:
            with State(db_path) as st:
                msg = fn(st, form)
        except LibraryError as e:
            return _back(back, err=str(e))
        return _back(back, msg=msg)

    @app.post("/favorites/uptodate")
    async def up_to_date(request: Request):
        """You say you have what the source lists (a count that was stale when the book came)."""
        def fn(st, form):
            nid = _int(_one(form, "id"))
            check = st.get_favorite(nid) if nid is not None else None
            if check is None or check["seen"] is None:
                raise LibraryError("check the book first")
            st.set_chapters(nid, check["seen"])
            return "marked as up to date"
        return await _change(request, fn)

    @app.post("/favorites/categories")
    async def book_categories(request: Request):
        def fn(st, form):
            nid = _int(_one(form, "id"))
            if nid is None:
                raise LibraryError("no book chosen")
            chosen = [i for i in (_int(x) for x in form.get("category", [])) if i is not None]
            library.set_categories(st, nid, chosen)
            return "categories saved"
        return await _change(request, fn)

    @app.post("/categories/create")
    async def category_create(request: Request):
        def fn(st, form):
            library.create_category(st, _one(form, "name"), _int(_one(form, "parent")))
            return "category created"
        return await _change(request, fn)

    @app.post("/categories/{category_id}/rename")
    async def category_rename(request: Request, category_id: int):
        def fn(st, form):
            library.rename_category(st, category_id, _one(form, "name"))
            return "category renamed"
        return await _change(request, fn)

    @app.post("/categories/{category_id}/delete")
    async def category_delete(request: Request, category_id: int):
        form = _form(await request.body())
        back = safe_next(_one(form, "next"), default="/favorites")
        with State(db_path) as st:
            category = st.get_category(category_id)
            if category is None:
                return _back(back, err="no such category")
            subcategories = [c for c in st.categories() if c["parent_id"] == category_id]
            ids = {category_id, *(c["id"] for c in subcategories)}
            held = sum(1 for member in st.categories_by_novel().values() if member & ids)
            if (subcategories or held) and _one(form, "confirm") != "yes":
                return templates.TemplateResponse(request, "confirm_delete_category.html", {
                    "category": category, "subcategories": subcategories, "held": held,
                    "back": back, "msg": "", "err": ""})
            library.delete_category(st, category_id)
        # the page filtered by what is gone would show nothing chosen: go to the whole list
        return _back("/favorites", msg="category deleted")
