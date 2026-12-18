"""FastAPI app: candidates list and novel detail. Plain forms, POST-redirect-GET."""
from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from ..state import State

HERE = Path(__file__).parent
STATES = ["candidate", "rejected", "approved", "downloaded", "inbox", "shelved", "discarded"]
# action -> (new state, decision recorded)
ACTIONS = {"approve": ("approved", "approve"), "reject": ("rejected", "reject"),
           "re-review": ("candidate", None)}


def _stage_results(state: State, novel_id: int) -> list[dict]:
    rows = state.db.execute("SELECT stage FROM stage_results WHERE novel_id=? ORDER BY ts, stage",
                            (novel_id,)).fetchall()
    return [state.get_stage(novel_id, r["stage"]) for r in rows]


def create_app(db_path, config_path=None, run_starter=None, missing=None, opener=None,
               fetch=None) -> FastAPI:
    app = FastAPI(title="novel-review")
    app.state.db_path = db_path
    app.state.config_path = config_path
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")  # autoescape on for .html

    @app.get("/")
    def candidates(request: Request, state: str = "", site: str = "", q: str = ""):
        with State(db_path) as st:
            novels = st.all_novels(state or None)
            sites = sorted({n["site"] for n in st.all_novels()})
            if site:
                novels = [n for n in novels if n["site"] == site]
            if q:
                novels = [n for n in novels if q.lower() in n["title"].lower()]
            for n in novels:
                stages = _stage_results(st, n["id"])
                n["stage_reason"] = "; ".join(
                    f"{s['stage']}: {s['verdict']}" + (f" ({s['reason']})" if s["reason"] else "")
                    for s in stages)
        return templates.TemplateResponse(request, "candidates.html", {
            "novels": novels, "states": STATES, "sites": sites,
            "f_state": state, "f_site": site, "q": q})

    @app.get("/novel/{novel_id}")
    def detail(request: Request, novel_id: int):
        with State(db_path) as st:
            novel = st.get_novel(novel_id)
            if novel is None:
                raise HTTPException(404, "no such novel")
            ctx = {"novel": novel, "stages": _stage_results(st, novel_id),
                   "scores": st.get_scores(novel_id), "decisions": st.decisions(novel_id)}
        return templates.TemplateResponse(request, "detail.html", ctx)

    @app.post("/novel/{novel_id}/action")
    async def action(request: Request, novel_id: int):
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        act = (form.get("action") or [""])[0]
        if act not in ACTIONS:
            raise HTTPException(400, "unknown action")
        new_state, decision = ACTIONS[act]
        with State(db_path) as st:
            if st.get_novel(novel_id) is None:
                raise HTTPException(404, "no such novel")
            scores = st.get_scores(novel_id)
            st.set_state(novel_id, new_state, reason=f"{act} by user")
            if decision:
                st.add_decision(novel_id, decision, ai_total=scores[-1]["total"] if scores else None)
        return RedirectResponse(f"/novel/{novel_id}", status_code=303)

    from .screens import register
    register(app, templates, db_path, config_path, run_starter, missing, opener)
    from .screens6 import register6
    register6(app, templates, config_path, db_path, fetch)
    return app
