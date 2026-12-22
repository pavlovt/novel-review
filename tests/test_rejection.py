"""Rejecting downloaded books with a reason, the chat that turns it into a rule, and the rules."""
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
import yaml
from fastapi.testclient import TestClient

from novel_review import library
from novel_review.ai_review import ChatTurn, Reviewer, ScreenResult
from novel_review.config import load_config
from novel_review.state import State
from novel_review.web import create_app
from novel_review.web.rejection_screens import chat_stage
from tests.test_ai_review import CFG, FakeClient, review_result

H = {"content-type": "application/x-www-form-urlencoded"}


# state and library ----------------------------------------------------------------------------

def test_rules_can_be_added_switched_off_edited_and_deleted():
    st = State(":memory:")
    a = st.add_rule("  The hero has a harem. ", "all")
    b = st.add_rule("Heavy gore", "fantasy")
    assert [r["text"] for r in st.rules()] == ["The hero has a harem.", "Heavy gore"]
    st.update_rule(a, active=False)
    assert [r["id"] for r in st.rules(active_only=True)] == [b]
    st.update_rule(b, text="Graphic gore", scope="all")
    assert st.rules()[1]["text"] == "Graphic gore" and st.rules()[1]["scope"] == "all" and st.rules()[1]["active"]
    st.delete_rule(a)
    assert [r["id"] for r in st.rules()] == [b]


def test_reject_moves_the_book_and_records_why(tmp_path):
    cfg = load_config("config.yaml")
    cfg.download.library_dir = str(tmp_path / "lib")
    st = State(tmp_path / "s.db")
    nid = st.add_novel(url="https://x.com/1", site="x.com", title="Book")
    f = library.inbox_dir(cfg) / "b.epub"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"epub")
    st.set_state(nid, "inbox", file_path=str(f))
    rid = library.reject(st, cfg, nid, ["weak prose"], "too many adverbs", "fantasy")
    book = st.get_novel(nid)
    assert book["state"] == "discarded" and not f.exists() and (library.discarded_dir(cfg) / "b.epub").is_file()
    assert book["reason"] == "weak prose; too many adverbs"
    rej = st.rejection_of(nid)
    assert (rej["id"], rej["tags"], rej["note"], rej["category"]) == (rid, ["weak prose"], "too many adverbs", "fantasy")
    assert [d["decision"] for d in st.decisions(nid)] == ["discard"]       # AI-vs-you still sees it
    library.undo_discard(st, cfg, nid)
    assert st.get_novel(nid)["state"] == "inbox"


# the AI side ------------------------------------------------------------------------------------

def prompts(client):
    return [c["messages"][0]["content"] for c in client.calls]


def test_your_rules_join_the_exclusion_rules_of_their_category():
    rules = [("all", "The hero has a harem."), ("fantasy", "Heavy gore."), ("sci-fi", "Time travel.")]
    client = FakeClient({"claude-haiku-5-5": [ScreenResult(fits_category=True), review_result(8)]})
    r = Reviewer(client, CFG, rules)
    r.screen("T", "synopsis", "fantasy")
    r.review("T", "fantasy", ["ch1"])
    for p in prompts(client):
        assert "The hero has a harem." in p and "Heavy gore." in p and "Time travel." not in p


def test_a_book_that_breaks_your_rule_is_rejected_with_the_rule_as_the_reason():
    client = FakeClient({"claude-haiku-5-5": [review_result(9, exclusions_hit=["The hero has a harem."])]})
    v = Reviewer(client, CFG, [("all", "The hero has a harem.")]).review("T", "fantasy", ["ch1"])
    assert v.decision == "reject" and "The hero has a harem." in v.reason


def chat_client(*turns):
    return FakeClient({"claude-haiku-5-5": list(turns)})


def test_chat_turn_asks_then_stops_asking_after_three_questions():
    client = chat_client(ChatTurn(question="Always, or only when it dominates?", scope="elsewhere"),
                         ChatTurn(question="One more?", rule="Late-arriving harem."))
    r = Reviewer(client, CFG)
    novel = {"title": "T", "synopsis": "A hero rises."}
    first = r.rejection_turn(novel, "fantasy", ["content I don't want"], "harem", [], ["fantasy", "sci-fi"])
    assert first.question and first.scope == "all"           # a scope that is no category falls back to 'all'
    talk = [{"role": "assistant", "text": f"q{i}", "rule": None} for i in range(3)]
    last = r.rejection_turn(novel, "fantasy", [], "harem", talk, ["fantasy"])
    assert last.question == "" and last.rule == "Late-arriving harem."
    assert "propose a rule now" in prompts(client)[1] and "harem" in prompts(client)[0]


# the web flow -----------------------------------------------------------------------------------

class Web:
    def __init__(self, tmp_path, turns):
        self.lib, self.db = tmp_path / "lib", tmp_path / "t.db"
        cfgp = tmp_path / "config.yaml"
        cfgp.write_text(yaml.safe_dump({
            "categories": {"fantasy": {"genres": ["fantasy"]}, "sci-fi": {"genres": ["sci-fi"]}},
            "download": {"library_dir": str(self.lib)}, "default_quota": {"fantasy": 3},
        }), encoding="utf-8")
        self.turns, self.asked = list(turns), []
        self.client = TestClient(create_app(self.db, cfgp, chatter=self.chatter))

    def chatter(self, cfg, rules, novel, category, tags, note, transcript, categories):
        self.asked.append({"rules": rules, "category": category, "tags": tags, "note": note,
                           "talk": [m["text"] for m in transcript], "categories": categories})
        t = self.turns.pop(0)
        if isinstance(t, Exception):
            raise t
        return t

    def post(self, path, **data):
        return self.client.post(path, content=urlencode(data, doseq=True), headers=H, follow_redirects=True)

    def book(self, state="inbox", genres=("Fantasy",)):
        with State(self.db) as st:
            nid = st.add_novel(url="https://x.com/1", site="x.com", title="Harem Tale", genres=list(genres))
            f = self.lib / "_inbox" / "b.epub"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"epub")
            st.set_state(nid, state, file_path=str(f))
        return nid


@pytest.fixture
def web(tmp_path):
    return Web(tmp_path, [])


def test_reject_chat_question_then_proposal_then_saved_rule(tmp_path):
    w = Web(tmp_path, [ChatTurn(question="Is a harem always a dealbreaker?"),
                       ChatTurn(rule="The main character has several romantic partners.", scope="fantasy")])
    nid = w.book()
    assert "Harem Tale" in w.client.get(f"/novel/{nid}/reject").text
    r = w.post(f"/novel/{nid}/reject", tag="content I don't want", note="harem from chapter 10")
    assert "Is a harem always a dealbreaker?" in r.text and "Your answer" in r.text
    assert w.asked[0]["category"] == "fantasy" and w.asked[0]["tags"] == ["content I don't want"]
    with State(w.db) as st:
        assert st.get_novel(nid)["state"] == "discarded"
        rid = st.rejection_of(nid)["id"]
    r = w.post(f"/rejection/{rid}/answer", text="Yes, always")
    assert "Proposed rule: The main character has several romantic partners." in r.text
    assert w.asked[1]["talk"] == ["Is a harem always a dealbreaker?", "Yes, always"]
    r = w.post(f"/rejection/{rid}/rule", action="save", text="The hero has several romantic partners.",
               scope="fantasy")
    assert "rule saved" in r.text and "The hero has several romantic partners." in r.text
    with State(w.db) as st:
        [rule] = st.rules()
        assert (rule["scope"], rule["rejection_id"]) == ("fantasy", rid)
        assert chat_stage(st.chat(rid)) == "closed"
    assert "Rule saved" in w.client.get(f"/rejection/{rid}").text
    # the next chat is told about the existing rule
    w.turns.append(ChatTurn())
    nid2 = w.book()
    assert nid2 == nid                                  # same url: the helper reuses the novel
    with State(w.db) as st:
        st.set_state(nid, "inbox")
    w.post(f"/novel/{nid}/reject", note="again")
    assert w.asked[-1]["rules"] == [("fantasy", "The hero has several romantic partners.", False)]


def test_nothing_to_learn_closes_the_chat(tmp_path):
    w = Web(tmp_path, [ChatTurn(comment="That sounds like taste, not a rule.")])
    nid = w.book()
    r = w.post(f"/novel/{nid}/reject", tag="weak prose")
    assert "taste" in r.text and "Your answer" not in r.text and "Back to the inbox" in r.text
    with State(w.db) as st:
        assert st.rules() == []


def test_no_rule_button_closes_without_a_rule(tmp_path):
    w = Web(tmp_path, [ChatTurn(question="Why?")])
    nid = w.book()
    w.post(f"/novel/{nid}/reject", tag="weak prose")
    with State(w.db) as st:
        rid = st.rejection_of(nid)["id"]
    r = w.post(f"/rejection/{rid}/rule", action="skip")
    assert "no rule added" in r.text
    with State(w.db) as st:
        assert st.rules() == [] and chat_stage(st.chat(rid)) == "closed"


def test_when_claude_is_unreachable_the_book_is_still_rejected(tmp_path):
    w = Web(tmp_path, [RuntimeError("no network"), ChatTurn(question="What bothered you?")])
    nid = w.book()
    r = w.post(f"/novel/{nid}/reject", tag="weak prose")
    assert "could not be reached (no network)" in r.text and "Ask Claude about it" in r.text
    with State(w.db) as st:
        assert st.get_novel(nid)["state"] == "discarded"
        rid = st.rejection_of(nid)["id"]
    assert "What bothered you?" in w.post(f"/rejection/{rid}/answer").text


def test_reject_needs_a_reason_and_an_inbox_book(tmp_path):
    w = Web(tmp_path, [])
    nid = w.book()
    assert "tick a reason or explain why" in w.post(f"/novel/{nid}/reject").text
    with State(w.db) as st:
        assert st.get_novel(nid)["state"] == "inbox"
    (tmp_path / "b").mkdir()
    other = Web(tmp_path / "b", [])
    shelved = other.book(state="shelved")
    assert "only books waiting in the inbox" in other.client.get(f"/novel/{shelved}/reject").text


def test_inbox_offers_reject_and_shows_the_reason_of_discarded_books(tmp_path):
    w = Web(tmp_path, [ChatTurn(question="Why?")])
    nid = w.book()
    assert f"/novel/{nid}/reject" in w.client.get("/inbox").text
    w.post(f"/novel/{nid}/reject", tag="weak prose", note="adverbs everywhere")
    page = w.client.get("/inbox").text
    assert "weak prose; adverbs everywhere" in page and "/rejection/" in page


def test_rules_page_add_edit_switch_and_delete(tmp_path):
    w = Web(tmp_path, [])
    assert "No rules yet" in w.client.get("/rules").text
    assert "rule added" in w.post("/rules/add", text="No tentacles", scope="sci-fi").text
    assert "write the rule" in w.post("/rules/add", text="", scope="all").text
    assert "write the rule" in w.post("/rules/add", text="x", scope="western").text
    with State(w.db) as st:
        rid = st.rules()[0]["id"]
    assert "rule saved" in w.post(f"/rules/{rid}/update", action="save", text="No tentacle romance", scope="all").text
    assert "switched off" in w.post(f"/rules/{rid}/update", action="toggle").text
    with State(w.db) as st:
        assert st.rules(active_only=True) == [] and st.rules()[0]["text"] == "No tentacle romance"
    ask = w.post(f"/rules/{rid}/update", action="delete")        # no confirmation yet: nothing is deleted
    assert "Delete this rule?" in ask.text and "Yes, delete the rule" in ask.text
    with State(w.db) as st:
        assert len(st.rules()) == 1
    assert "Delete this rule?" in w.client.get(f"/rules/{rid}/delete").text
    assert "rule deleted" in w.post(f"/rules/{rid}/update", action="delete", confirm="yes").text
    with State(w.db) as st:
        assert st.rules() == []
    assert "no such rule" in w.client.get(f"/rules/{rid}/delete", follow_redirects=True).text
    assert "no such rule" in w.post("/rules/999/update", action="toggle").text


def test_run_starter_gives_the_reviewer_your_active_rules(tmp_path, monkeypatch):
    import novel_review.web.run_screens as rs
    seen = {}
    monkeypatch.setattr("anthropic.Anthropic", lambda: object())
    monkeypatch.setattr(rs, "load_config", lambda p: CFG)
    monkeypatch.setattr(rs.threading, "Thread", lambda target, daemon: SimpleNamespace(start=lambda: None))
    monkeypatch.setattr("novel_review.web.run_screens.Reviewer", lambda c, cfg, rules, **kw: seen.update(rules=rules),
                        raising=False)
    import novel_review.ai_review as ar
    monkeypatch.setattr(ar, "Reviewer", lambda c, cfg, rules, **kw: seen.update(rules=rules))
    with State(tmp_path / "s.db") as st:
        st.add_rule("on", "all")
        off = st.add_rule("off", "all")
        st.update_rule(off, active=False)
    rs.default_run_starter(tmp_path / "s.db", None, {"fantasy": 1}, [])
    assert seen["rules"] == [("all", "on", False)]


def test_a_chapters_only_rule_is_left_out_of_the_synopsis_screen_but_used_in_the_review(tmp_path):
    st = State(tmp_path / "s.db")
    a = st.add_rule("Heavy gore", "all")
    st.add_rule("Purely everyday life, no conflict", "all", chapters_only=True)
    assert [r["chapters_only"] for r in st.rules()] == [0, 1]
    assert st.active_rules() == [("all", "Heavy gore", False), ("all", "Purely everyday life, no conflict", True)]
    r = Reviewer(None, CFG, st.active_rules())
    screen, review = r.exclusions("fantasy", synopsis_only=True), r.exclusions("fantasy")
    assert "Heavy gore" in screen and "Purely everyday" not in screen
    assert "Heavy gore" in review and "Purely everyday" in review
    st.update_rule(a, chapters_only=True)
    assert all(row["chapters_only"] for row in st.rules())
    assert Reviewer(None, CFG, [("all", "old style two-part rule")]).user_rules == [("all", "old style two-part rule", False)]
    st.close()


def test_reject_with_a_stuck_shelf_copy_still_opens_the_chat(tmp_path, monkeypatch):
    w = Web(tmp_path, [ChatTurn(question="Is a harem always a dealbreaker?")])
    nid = w.book()
    cfg = load_config(tmp_path / "config.yaml")
    with State(w.db) as st:
        shelf, other = library.create_shelf(st, cfg, "keep"), library.create_shelf(st, cfg, "later")
        stuck = library.accept(st, cfg, nid, shelf)
    real = Path.unlink

    def unlink(self, *args, **kwargs):
        if self.resolve() == stuck.resolve():
            raise PermissionError(f"in use: {self}")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    r = w.post(f"/novel/{nid}/reject", tag="weak prose")
    assert "Is a harem always a dealbreaker?" in r.text and "could not be removed" in r.text
    assert r.url.path.startswith("/rejection/")
    # the Shelves page offers only Remove for the leftover, and moving it is refused
    page = w.client.get("/shelves").text
    assert "Leftover copy" in page and 'action="/shelves/remove"' in page
    assert 'action="/shelves/move"' not in page and 'value="read">Already read' not in page
    r = w.post("/shelves/move", id=nid, shelf=other, from_shelf=shelf)
    assert "leftover copy" in r.text and stuck.is_file()


def test_removing_a_leftover_keeps_a_read_book_read_when_its_file_is_gone(tmp_path):
    w = Web(tmp_path, [])
    nid = w.book()
    cfg = load_config(tmp_path / "config.yaml")
    with State(w.db) as st:
        shelf = library.create_shelf(st, cfg, "keep")
        copy = library.accept(st, cfg, nid, shelf)
        st.set_state(nid, "read", file_path=str(tmp_path / "gone.epub"))
        library.remove_from_shelf(st, cfg, nid, shelf)
        assert not copy.exists() and st.get_novel(nid)["state"] == "read"
