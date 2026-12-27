import pytest
from fastapi.testclient import TestClient

from novel_review.state import State
from novel_review.web import create_app


@pytest.fixture
def client(tmp_path):
    db = tmp_path / "t.db"
    with State(db) as st:
        a = st.add_novel(url="https://a.com/x", site="a.com", title="Alpha <b>Tale</b>",
                         synopsis="A story", genres=["fantasy"])
        st.add_novel(url="https://b.com/y", site="b.com", title="Beta")
        st.set_stage(a, "stage1", "pass", "rating ok")
        st.add_score(a, "haiku", {"prose": 7}, 7.5, "solid prose")
    return TestClient(create_app(db, tmp_path / "config.yaml"))


def test_list_and_filters(client):
    r = client.get("/")
    assert "Beta" in r.text and "stage1: pass (rating ok)" in r.text
    assert "<b>Tale</b>" not in r.text and "&lt;b&gt;Tale" in r.text  # escaped
    assert "Beta" not in client.get("/", params={"site": "a.com"}).text
    assert "Alpha" not in client.get("/", params={"q": "bet"}).text
    assert "Alpha" not in client.get("/", params={"state": "rejected"}).text


def test_detail_shows_scores(client):
    r = client.get("/novel/1")
    assert "haiku" in r.text and "7.5" in r.text and "prose: 7" in r.text and "solid prose" in r.text
    assert client.get("/novel/99").status_code == 404


def test_approve_reject_rereview(client):
    for action, state in [("approve", "approved"), ("reject", "rejected"), ("re-review", "candidate")]:
        r = client.post("/novel/1/action", content=f"action={action}",
                        headers={"content-type": "application/x-www-form-urlencoded"},
                        follow_redirects=False)
        assert r.status_code == 303
        assert f'state-{state}' in client.get("/novel/1").text
    decisions = [d["decision"] for d in State(client.app.state.db_path).decisions(1)]
    assert decisions == ["approve", "reject"]
    assert client.post("/novel/1/action", content="action=bogus").status_code == 400


FORM = {"content-type": "application/x-www-form-urlencoded"}


@pytest.mark.parametrize("state", ["inbox", "shelved", "discarded"])
def test_books_with_a_file_cannot_be_approved_rejected_or_rereviewed(client, tmp_path, state):
    with State(client.app.state.db_path) as st:
        st.set_state(1, state, file_path=str(tmp_path / "a.epub"))
    page = client.get("/novel/1").text
    for action, label in [("approve", "Approve"), ("reject", "Reject"), ("re-review", "Re-review")]:
        assert f">{label}</button>" not in page
        r = client.post("/novel/1/action", content=f"action={action}", headers=FORM)
        assert r.status_code == 400
    with State(client.app.state.db_path) as st:
        assert st.get_novel(1)["state"] == state and st.decisions(1) == []


def test_only_actions_that_change_something_are_offered(client):
    def offered():
        page = client.get("/novel/2").text
        return [label for label in ("Approve", "Reject", "Re-review", "Download now")
                if f">{label}</button>" in page]

    assert offered() == ["Approve", "Reject", "Download now"]          # candidate
    with State(client.app.state.db_path) as st:
        st.set_state(2, "rejected")
    assert offered() == ["Approve", "Re-review", "Download now"]      # you may still take a rejected book
    assert client.post("/novel/2/action", content="action=reject", headers=FORM).status_code == 400
    with State(client.app.state.db_path) as st:
        st.set_state(2, "approved")
    assert offered() == ["Reject", "Re-review", "Download now"]


def test_a_rejected_duplicate_links_to_the_original_book(client):
    with State(client.app.state.db_path) as st:
        st.set_state(2, "rejected", "duplicate of #1: same title and author")
    page = client.get("/novel/2").text
    assert '<a href="/novel/1">#1 Alpha &lt;b&gt;Tale&lt;/b&gt;</a> (a.com): same title and author' in page
    assert 'class="back' in client.get("/novel/1").text
    with State(client.app.state.db_path) as st:      # an original no longer stored: plain text
        st.set_state(2, "rejected", "duplicate of #99: same title and author")
    page = client.get("/novel/2").text
    assert "duplicate of #99: same title and author" in page and "/novel/99" not in page


def test_sample_chapters_are_shown_as_paragraphs(client):
    with State(client.app.state.db_path) as st:
        st.save_samples(2, [(1, "Start", "First <i>line</i>.\n\n  Second line.\n")])
        st.set_state(2, "rejected", "weak prose")
    page = client.get("/novel/2").text
    assert "<p>First &lt;i&gt;line&lt;/i&gt;.</p><p>Second line.</p></div>" in page
