"""Without an API key a run downloads its books unreviewed, and the dashboard says so."""
from types import SimpleNamespace

import anthropic
import pytest
from fastapi.testclient import TestClient

from novel_review import ai_review, cli, pipeline
from novel_review.ai_review import NO_KEY, AIFatal, Reviewer, ScreenResult, make_client
from novel_review.dedup import normalize_url
from novel_review.state import State
from novel_review.web import create_app
from tests.test_runner import FANTASY, World, cand


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, [cand(t, "Fantasy", 9.5 - i * 0.1) for i, t in enumerate(FANTASY)])
    yield w
    w.state.close()


def test_a_run_without_a_key_downloads_the_books_for_you_to_judge(world):
    s = world.run({"fantasy": 3}, Reviewer(None, world.cfg))
    assert s.quotas == {"fantasy": (3, 3)} and not s.errors
    assert world.state.get_run(s.run_id)["status"] == "finished"
    assert "without an AI review" in s.text()
    inbox = world.state.all_novels("inbox")
    assert [n["title"] for n in inbox] == FANTASY[:3]
    for n in inbox:
        assert n["file_path"] and not n["confirmed"] and not world.state.get_scores(n["id"])
        stage5 = world.state.get_stage(n["id"], "stage5")
        assert (stage5["verdict"], stage5["reason"]) == ("hold", pipeline.NOT_REVIEWED)
        assert world.state.get_stage(n["id"], "stage2_ai") is None


def test_the_other_checks_still_reject_without_a_key(world):
    world.books.insert(0, cand("Barely Begun", "Fantasy", 9.9, chapters=1))
    s = world.run({"fantasy": 2}, Reviewer(None, world.cfg))
    assert s.quotas == {"fantasy": (2, 2)}
    assert [n["title"] for n in world.state.all_novels("rejected")] == ["Barely Begun"]


def test_a_book_waiting_for_a_batch_is_left_alone_without_a_key(world):
    nid = world.state.add_novel(url=world.books[0].url, site="novelfull.com", title=FANTASY[0], genres=["Fantasy"])
    world.state.add_pending(nid, "prompt")
    world.state.set_batch([nid], "batch_1")
    s = world.run({"fantasy": 2}, Reviewer(None, world.cfg))
    assert s.quotas == {"fantasy": (2, 2)} and not s.pending and not s.errors
    assert world.state.get_novel(nid)["state"] == "candidate" and world.state.is_pending(nid)
    assert world.state.batches_in_flight() == ["batch_1"]


def test_make_client_tells_whether_there_is_a_key(monkeypatch):
    def sdk(**found):
        monkeypatch.setattr(anthropic, "Anthropic", lambda: SimpleNamespace(
            **{"api_key": None, "auth_token": None, "credentials": None, **found}))
        return make_client()
    assert sdk() is None
    assert sdk(api_key="k") and sdk(auth_token="t") and sdk(credentials=object())

    def broken():
        raise anthropic.AnthropicError("profile not found")
    monkeypatch.setattr(anthropic, "Anthropic", broken)
    assert make_client() is None


def test_a_call_without_a_key_says_what_is_missing(world):
    with pytest.raises(AIFatal, match="ANTHROPIC_API_KEY"):
        Reviewer(None, world.cfg)._parse("m", "s", "u", ScreenResult, 10, "low")


def test_the_review_command_reports_a_missing_or_rejected_key(tmp_path, monkeypatch, capsys):
    db = tmp_path / "s.db"
    with State(db) as st:
        nid = st.add_novel(url=normalize_url("https://novelfull.com/x.html"), site="novelfull.com", title="X", genres=["Fantasy"])
        st.set_stage(nid, "stage1", "pass")
    args = ["--config", "config.yaml", "--db", str(db), "review", "https://novelfull.com/x.html", "--category", "fantasy"]
    monkeypatch.setattr(ai_review, "make_client", lambda: None)
    assert cli.main(args) == 2 and NO_KEY in capsys.readouterr().out
    with State(db) as st:
        assert st.get_stage(nid, "stage1")   # nothing was cleared

    def rejected(*a, **kw):
        raise AIFatal("key rejected")
    monkeypatch.setattr(ai_review, "make_client", lambda: object())
    monkeypatch.setattr(pipeline, "review_novel", rejected)
    assert cli.main(args) == 2 and "key rejected" in capsys.readouterr().out


@pytest.mark.parametrize("client, warned", [(None, True), (object(), False)])
def test_the_dashboard_warns_when_there_is_no_key(tmp_path, monkeypatch, client, warned):
    monkeypatch.setattr(ai_review, "make_client", lambda: client)
    page = TestClient(create_app(tmp_path / "t.db", tmp_path / "config.yaml")).get("/dashboard").text
    assert ("No AI key." in page) is warned


def test_the_app_opens_on_the_dashboard_and_old_candidate_links_still_work(tmp_path):
    c = TestClient(create_app(tmp_path / "t.db", tmp_path / "config.yaml"), follow_redirects=False)
    assert c.get("/").headers["location"] == "/dashboard"
    assert c.get("/?state=rejected&page=2").headers["location"] == "/candidates?state=rejected&page=2"
    assert "<h1>Candidates (0)</h1>" in c.get("/candidates").text
