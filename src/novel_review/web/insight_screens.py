"""AI vs you (your decisions against the AI score) and book covers read from the EPUB."""
from __future__ import annotations

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response

from .. import library
from ..config import load_config
from ..state import State

_KEEP = {"accept", "approve", "read"}
_W, _PAD = 600, 20  # plot width and side padding, in SVG units


def ai_vs_you(state: State, accept_at: float) -> dict:
    """Latest decision per novel that has an AI score, plus agreement per threshold."""
    latest: dict[int, dict] = {}
    for d in state.decisions():
        if d["ai_total"] is not None:
            latest[d["novel_id"]] = d
    points = []
    for nid, d in latest.items():
        novel = state.get_novel(nid)
        points.append({"id": nid, "title": novel["title"] if novel else f"#{nid}",
                       "score": d["ai_total"], "decision": d["decision"],
                       "kept": d["decision"] in _KEEP})
    points.sort(key=lambda p: p["score"], reverse=True)
    top = max([10.0, *(p["score"] for p in points)])
    for p in points:
        p["x"] = round(_PAD + (_W - 2 * _PAD) * p["score"] / top, 1)

    def agree(t: float) -> int:
        return sum(p["kept"] == (p["score"] >= t) for p in points)

    steps = sorted({accept_at, *(x / 2 for x in range(8, 19))})
    return {"points": points, "total": len(points), "agree": agree(accept_at),
            "thresholds": [{"at": t, "agree": agree(t), "current": t == accept_at} for t in steps],
            "accept_x": round(_PAD + (_W - 2 * _PAD) * accept_at / top, 1), "top": top}


def register7(app: FastAPI, templates, db_path, config_path) -> None:
    @app.get("/ai-vs-you")
    def ai_vs_you_page(request: Request):
        try:
            accept_at, note = load_config(config_path or "config.yaml").review.accept_at, ""
        except Exception as e:  # noqa: BLE001 - the screen still works without the config
            accept_at, note = 7.0, f"cannot load config ({e}); using 7.0"
        with State(db_path) as st:
            ctx = ai_vs_you(st, accept_at)
        return templates.TemplateResponse(request, "ai_vs_you.html", {
            **ctx, "accept_at": accept_at, "note": note})

    @app.get("/cover/{novel_id}")
    def cover(novel_id: int):
        with State(db_path) as st:
            novel = st.get_novel(novel_id)
        found = library.cover_image(novel["file_path"]) if novel and novel["file_path"] else None
        if found is None:
            raise HTTPException(404, "no cover")
        data, mime = found
        return Response(data, media_type=mime, headers={"Cache-Control": "max-age=3600"})
