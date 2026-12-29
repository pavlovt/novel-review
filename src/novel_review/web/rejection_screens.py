"""Rejecting a downloaded book with a reason, the chat that turns the reason into a rule, and the
page where you keep those rules. The rules are added to the exclusion rules of every later review."""
from __future__ import annotations

import logging
from urllib.parse import urlencode

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse

from .. import library
from ..config import load_config
from ..filters import Candidate, matching_categories
from ..library import LibraryError
from ..state import State
from .run_screens import _back, _form, _one, configs_by_language

log = logging.getLogger(__name__)
LANGUAGE_NAMES = {"en": "English", "ru": "Russian"}

# the quick reasons offered on the reject form
REASONS = ("doesn't fit the category", "weak prose", "bad grammar or translation", "slow or padded pacing",
           "characters I dislike", "unoriginal or cliche", "content I don't want", "something else")


def default_chatter(cfg, rules, novel, category, tags, note, transcript, categories):
    """One turn of the chat, from Claude (needs ANTHROPIC_API_KEY)."""
    from ..ai_review import Reviewer, make_client
    return Reviewer(make_client(), cfg, rules).rejection_turn(
        novel, category, tags, note, transcript, categories)


def chat_stage(chat: list[dict]) -> str:
    """Where the conversation is: 'closed', 'propose' (a rule waits for you), 'question' (an
    answer is wanted) or 'start' (nothing was said yet)."""
    if any(m["role"] == "system" and m["text"] == "closed" for m in chat):
        return "closed"
    talk = [m for m in chat if m["role"] in ("assistant", "user")]
    if not talk or talk[-1]["role"] == "user":
        return "start"
    return "propose" if talk[-1]["rule"] else "question"


def register(app: FastAPI, templates, db_path, config_path, chatter=None) -> None:
    chatter = chatter or default_chatter

    def cfg():
        try:
            return load_config(config_path or "config.yaml")
        except Exception as e:
            raise LibraryError(f"cannot load config: {e}") from e

    def configs() -> dict:
        """{language: config}: config.yaml (LibraryError when it cannot be loaded, as before), then
        each config.<language>.yaml next to it that loads (config.ru.yaml for Russian books)."""
        main = cfg()
        return {main.language: main,
                **{k: c for k, c in configs_by_language(config_path).items() if k != main.language}}

    def book_cfg(st: State, novel: dict):
        """The config of the book's language: its categories, and the language of the prompts."""
        cfgs = configs()
        return cfgs.get(library.book_language(st, novel, list(cfgs.values()))) or next(iter(cfgs.values()))

    def scopes() -> list[tuple[str, str]]:
        """(category, label) for every category a rule can be scoped to, of every language. The
        names differ between languages (Russian ones end in -ru); the label names the language
        when there is more than one."""
        cfgs = configs()
        return [(cat, f"{cat} only" + (f" ({LANGUAGE_NAMES.get(lang, lang)})" if len(cfgs) > 1 else ""))
                for lang, c in cfgs.items() for cat in c.categories]

    def page(request: Request, name: str, ctx: dict):
        q = request.query_params
        return templates.TemplateResponse(request, name, {
            **ctx, "msg": q.get("msg", ""), "err": q.get("err", "")})

    def take_turn(st: State, rid: int) -> None:
        """Ask for the next thing to say and store it; a failure becomes a note in the chat. The
        chat uses the config of the book's language (its categories, its prompts). Raises
        LibraryError when config.yaml cannot be loaded."""
        rej = st.get_rejection(rid)
        novel = st.get_novel(rej["novel_id"])
        c = book_cfg(st, novel)
        talk = [m for m in st.chat(rid) if m["role"] in ("assistant", "user")]
        rules = st.active_rules()
        try:
            turn = chatter(c, rules, novel, rej["category"], rej["tags"], rej["note"], talk,
                           list(c.categories))
        except Exception as e:  # noqa: BLE001 - any failure of the API must not lose the rejection
            log.warning("rejection chat failed: %s", e)
            st.add_chat(rid, "system", f"Claude could not be reached ({e}). "
                                       "You can write the rule yourself under My rules on the Config page.")
            return
        if turn.rule:
            st.add_chat(rid, "assistant", turn.comment, turn.rule, turn.scope)
        elif turn.question:
            st.add_chat(rid, "assistant", (turn.comment + " " + turn.question).strip())
        else:
            st.add_chat(rid, "assistant", turn.comment or "I could not turn this into a rule; it may "
                        "just be a matter of taste.")
            st.add_chat(rid, "system", "closed")

    # reject a downloaded book ----------------------------------------------------------------
    @app.get("/novel/{novel_id}/reject")
    def reject_form(request: Request, novel_id: int):
        with State(db_path) as st:
            novel = st.get_novel(novel_id)
            favorite = st.get_favorite(novel_id) is not None
        if novel is None or novel["state"] != "inbox":
            return _back("/inbox", err="only books waiting in the inbox can be rejected here")
        return page(request, "reject.html", {"novel": novel, "reasons": REASONS, "favorite": favorite})

    @app.post("/novel/{novel_id}/reject")
    async def reject(request: Request, novel_id: int):
        form = _form(await request.body())
        tags = [t for t in form.get("tag", []) if t in REASONS]
        note = _one(form, "note").strip()
        if not tags and not note:
            return _back(f"/novel/{novel_id}/reject", err="tick a reason or explain why")
        try:
            c = cfg()
            with State(db_path) as st:
                novel = st.get_novel(novel_id)
                if novel is None or novel["state"] != "inbox":
                    return _back("/inbox", err="only books waiting in the inbox can be rejected here")
                # its category is one of its own language's (a Russian book: config.ru.yaml's)
                cats = matching_categories(Candidate.from_row(novel), book_cfg(st, novel))
                drop = _one(form, "drop_favorite") == "yes"
                rid = library.reject(st, c, novel_id, tags, note, cats[0] if cats else None,
                                     drop_favorite=drop)
                take_turn(st, rid)
        except (LibraryError, OSError) as e:
            return _back("/inbox", err=str(e))
        return _back(f"/rejection/{rid}")

    # the chat -----------------------------------------------------------------------------------
    @app.get("/rejection/{rid}")
    def rejection(request: Request, rid: int):
        with State(db_path) as st:
            rej = st.get_rejection(rid)
            if rej is None:
                return _back("/inbox", err="no such rejection")
            chat = st.chat(rid)
            novel = st.get_novel(rej["novel_id"])
            saved = [r for r in st.rules() if r["rejection_id"] == rid]
        try:
            categories = scopes()
        except LibraryError:
            categories = []
        stage = chat_stage(chat)
        last = next((m for m in reversed(chat) if m["role"] == "assistant"), None)
        return page(request, "rejection.html", {
            "rej": rej, "novel": novel, "chat": chat, "stage": stage, "saved": saved,
            "proposal": last if stage == "propose" else None, "categories": categories})

    @app.post("/rejection/{rid}/answer")
    async def rejection_answer(rid: int, request: Request):
        text = _one(_form(await request.body()), "text").strip()
        try:
            cfg()             # no usable config.yaml: the answer is not stored (the chat needs it)
            with State(db_path) as st:
                if st.get_rejection(rid) is None:
                    return _back("/inbox", err="no such rejection")
                if text:
                    st.add_chat(rid, "user", text)
                take_turn(st, rid)
        except LibraryError as e:
            return _back(f"/rejection/{rid}", err=str(e))
        return RedirectResponse(f"/rejection/{rid}", status_code=303)

    @app.post("/rejection/{rid}/rule")
    async def rejection_rule(rid: int, request: Request):
        form = _form(await request.body())
        text, scope = _one(form, "text").strip(), _one(form, "scope") or "all"
        with State(db_path) as st:
            if st.get_rejection(rid) is None:
                return _back("/inbox", err="no such rejection")
            if _one(form, "action") != "save":
                st.add_chat(rid, "system", "closed")
                return _back("/inbox", msg="rejected; no rule added")
            try:
                allowed = ["all", *dict(scopes())]
            except LibraryError as e:
                return _back(f"/rejection/{rid}", err=str(e))
            if not text or scope not in allowed:
                return _back(f"/rejection/{rid}", err="write the rule and choose where it applies")
            st.add_rule(text, scope, rid)
            st.add_chat(rid, "system", "closed")
        return back_rules(msg="rule saved: it applies to the next review")

    # your rules: a section of the Config page ---------------------------------------------------
    def rules_ctx() -> dict:
        """What the My rules section shows."""
        with State(db_path) as st:
            rules = st.rules()
        try:
            categories = scopes()
        except LibraryError:
            categories = []
        return {"rules": rules, "rule_scopes": categories}

    app.state.rules_ctx = rules_ctx

    def back_rules(msg: str = "", err: str = "") -> RedirectResponse:
        """Back to the section, with what was done said there (the top of the page is out of view)."""
        q = urlencode({k: v for k, v in (("rmsg", msg), ("rerr", err)) if v})
        return RedirectResponse("/config" + (f"?{q}" if q else "") + "#rules", status_code=303)

    @app.get("/rules")
    def rules_page():
        """The page this section used to be: old links still arrive."""
        return back_rules()

    @app.post("/rules/add")
    async def rule_add(request: Request):
        form = _form(await request.body())
        text, scope = _one(form, "text").strip(), _one(form, "scope") or "all"
        try:
            allowed = ["all", *dict(scopes())]
        except LibraryError as e:
            return back_rules(err=str(e))
        if not text or scope not in allowed:
            return back_rules(err="write the rule and choose where it applies")
        with State(db_path) as st:
            st.add_rule(text, scope, chapters_only=_one(form, "chapters_only") == "1")
        return back_rules(msg="rule added")

    @app.get("/rules/{rule_id}/delete")
    def rule_delete_confirm(request: Request, rule_id: int):
        with State(db_path) as st:
            rule = next((r for r in st.rules() if r["id"] == rule_id), None)
        if rule is None:
            return back_rules(err="no such rule")
        return page(request, "delete_rule.html", {"rule": rule})

    @app.post("/rules/{rule_id}/update")
    async def rule_update(rule_id: int, request: Request):
        form = _form(await request.body())
        act = _one(form, "action")
        with State(db_path) as st:
            rule = next((r for r in st.rules() if r["id"] == rule_id), None)
            if rule is None:
                return back_rules(err="no such rule")
            if act == "delete":
                if _one(form, "confirm") != "yes":
                    return RedirectResponse(f"/rules/{rule_id}/delete", status_code=303)
                st.delete_rule(rule_id)
                return back_rules(msg="rule deleted")
            if act == "toggle":
                st.update_rule(rule_id, active=not rule["active"])
                return back_rules(msg="rule switched " + ("off" if rule["active"] else "on"))
            text, scope = _one(form, "text").strip(), _one(form, "scope") or rule["scope"]
            try:
                allowed = ["all", *dict(scopes())]
            except LibraryError as e:
                return back_rules(err=str(e))
            if not text or scope not in allowed:
                return back_rules(err="write the rule and choose where it applies")
            st.update_rule(rule_id, text=text, scope=scope,
                           chapters_only=_one(form, "chapters_only") == "1")
        return back_rules(msg="rule saved")


__all__ = ["REASONS", "chat_stage", "default_chatter", "register"]
